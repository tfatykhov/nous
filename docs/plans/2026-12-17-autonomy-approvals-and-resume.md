# Implementation plan for autonomous work and owner approvals

Proposed for Nous main at `c4fea954`, 17 December 2026. Four changes in merge order.

**Goal.** When a worker needs one restricted action, the owner can approve that exact action once. Nous runs it, records the outcome and continues the unfinished work. A restart or a change of worker must preserve the decision.

**Example.** A worker prepares a report but cannot deliver it. The owner approves the exact recipient, subject and body. The existing approval executor sends it once. The worker receives the delivery receipt and finishes its summary. A changed recipient requires a new decision. The worker never receives general email permission.

## Keep the existing execution contract

- [Proposal execution](../../nous/handlers/continuation_runner.py) already uses `claim_execution` → `execute_single_call` → `finish_execution`. Keep the database claim, ledger scope `proposal:{id}`, owner authentication, cancellation, server locks and validation at dispatch.
- [Proposal settlement](../../nous/brain/continuation.py) already records results and wakes a waiting batch when every proposal and question is settled. Preserve that rule. An approval authorizes one call. Only a confirmed result permits dependent work to proceed.
- Keep goal grants, worker tool lists, information boundaries, deadlines and spending limits. Broader permission inheritance is item 5 and outside this plan. No new policy service, scheduler or owner approval channel.

## 1. Remove permission dead ends

**Problem.** `make_propose_action_executor` checks a tool name where dispatch also checks arguments. A refused write can get the instruction to call it directly. Conversely, a server-locked action can reach the owner even though approval cannot unlock it.

- [ ] In [the runner](../../nous/api/runner.py), extract the side-effect-free checks shared by `_offered_tools` and `_authorize_checks` where needed. Use the current context, guard, grants and `_internal_call_violation`. Do not dispatch, log a fake refusal, spend a grant or open a ledger row during a preview.
- [ ] Pass the check into [the proposal executor](../../nous/handlers/continuation_runner.py). Resolve aliases and validate the exact arguments first. Preserve existing team, spawn, sandbox, cancellation and foreign-task restrictions. Apply this decision table in order.

| Condition | Response |
|---|---|
| Invalid call, hard restriction, or forbidden proposal type | Explain the reason and safe alternative. Stage nothing. |
| This turn may execute the exact call now | Tell the agent to call it directly. |
| A permitted one-off action passes the approved-action checks | Stage the exact call using the existing owner flow. |
| Eligibility cannot be established | Explain what is missing. Never guess that approval will fix it. |

For example, a workspace write outside the current intention folder can be proposed only if the normal approved file handler accepts that destination. An owner background restriction and a server lock have different meanings in [ToolGuard](../../nous/autonomy/tool_guard.py). Preserve them. A temporary lookup failure or a tool hidden by a safety filter must never become a route around that filter.

- [ ] Fix self-completion separately. [DynamicCheck.run](../../nous/heartbeat/dynamic.py) currently advertises both management tools when either is declared. List only usable operations. For an internal DAG check without a separate completion condition, support a strict `complete_check: true` in its existing JSON response. Pass eligibility from [`_launch_check_node`](../../nous/dag/orchestrator.py) via persisted metadata. Consume the signal inside the current run before its task exits, while `_CURRENT_CHECK_RUN` identifies the caller.
- [ ] Use the loader's existing locked disable path. Check the agent, immutable check ID, DAG node ownership and active run before mutation. Accept no target or action from the model. Keep final findings, sibling cancellation and failed-run handling. If self-completion is disallowed, reject that node at creation with an explanation of the supported wait conditions. Keep explicit completion checks authoritative.

**Pass when** a restricted but approvable write produces one proposal, a server lock produces none, an allowed call stays direct, and a check can finish only itself. Malformed output, replaced checks and cancelled runs cannot signal success.

## 2. Preserve an approval across turns and retries

**Problem.** [`stage_proposal`](../../nous/brain/continuation.py) deduplicates staged calls within one claim token. A subsequent turn can stage the same successful send under a new proposal ID. [Send deduplication](../../nous/api/idempotency.py) uses that ID, so a second approval can cause a second send.

- [ ] Start with a PostgreSQL regression. Approve a fake email, claim the resulting wake, then request the same operation again. Assert one send, one owner request and a usable receipt. Repeat after rebuilding the runner.
- [ ] Use the original proposal UUID as the operation reference. Carry it with the result and the checkpoint in item 4. Resolve references server-side by agent, root, originating work and exact normalized tool and arguments. Use the stored JSONB representation. Never trust a model-supplied success claim or match on a short ID alone.
- [ ] For an unlinked repeat in a later claim, check prior **published** proposals on this root for an exact match. Return the previous status and a bounded receipt when the work matches. If the intended operation is ambiguous, show the earlier receipt and require an explicit request for a new occurrence. Label the repeat on the owner prompt and require fresh approval. Identical content alone cannot authorize or suppress a separate scheduled occurrence.
- [ ] Keep prior outcomes separate from newly staged IDs in `ArrivalState.proposals`. Reusing a receipt must not force another `ask`. Preserve the same-claim cap and deduplication. Recheck under the existing root lock at publication to cover concurrent claims.

| Existing state | Recovery |
|---|---|
| Pending | Keep the original request and deadline. |
| Approved | Let the existing executor or recovery sweep claim it. |
| Executing | Wait for settlement. Never dispatch a second copy. |
| Executed | Return the stored result for this operation and continue. |
| Failed or uncertain | Reconcile ledger evidence. Keep unknown effects on hold. Never infer safe retry from an error string. |
| Rejected, expired or cancelled | Respect the decision. Replan or stop. Never silently renew it. |

**Pass when** duplicate taps, concurrent claims, a crash before dispatch and a restart after success produce at most one side effect per operation. Changed arguments, separate roots and intentional new occurrences cannot consume an earlier approval.

## 3. Preview the tools the worker will actually receive

**Problem.** [`worker_options.render_block`](../../nous/worker_options.py) prints requested tools before the runner removes unavailable ones. A worker assigned only `browser_task` without the necessary grant can receive just `submit_final_report`.

- [ ] Reuse the offer logic from item 1 with the **child's** kind, authority, root, frame and resolved tool list. Use [`ExecutionContext.for_subtask`](../../nous/api/execution_context.py) for persisted rows. For a proposed child, reuse the narrowing rules in [`prepare_intention`](../../nous/brain/intentions.py). Mark unresolved registration, frame or grant information as unknown.
- [ ] Run the preview in [`spawn_task` and `dag_create`](../../nous/api/tools.py) after resolving worker options and before creating work. Include inline spawns and recheck queued nodes at launch. For scheduled runs, evaluate the scheduled context at fire time. Fix `SCHEDULE_PROPOSAL_LINE` to explain that future fires have their own restrictions.
- [ ] Return missing tool names and actionable reasons to the planner. Treat `only_tools` as a ceiling. Warn on partial availability. For an explicit list with zero usable tools, return the blocker before enqueueing when the task has a known tool requirement, such as a sandbox assignment. Never infer a requirement from prose. Preserve report-only work, ordinary omitted lists and legacy behavior when requirements cannot be established.
- [ ] In [`execute_hardened`](../../nous/handlers/subtask_executor.py), render the effective list or label the requested list as an upper bound. Preserve team-specific checks, deferred tool loading and the final report. If permissions change after enqueue, the live authorization check wins.

**Pass when** a browser-only worker without a grant is never told the browser is available, a mixed assignment can use its remaining tools, and revocation between preview and dispatch still blocks the call. A preview cannot expand the child's authority.

## 4. Resume the blocked step automatically

**Problem.** [The hardened executor](../../nous/handlers/subtask_executor.py) saves an `incomplete_blocked` report. [The inbox](../../nous/heart/result_inbox.py) routes ordinary workers' partial results, but deliberately skips DAG workers. [`_sync_subtask_node`](../../nous/dag/orchestrator.py) currently fails the node on every non-completed outcome. Changing the worker alone will leave workflows stranded.

### 4a. Preserve the checkpoint and link the request

- [ ] Keep the finished worker row immutable. Reuse its summary, evidence references, next actions, blocked reason and original brief. Add an optional `blocked_tool` name to [the report schema](../../nous/api/subtask_tools.py) and [validated model](../../nous/heart/subtask_report.py). Accept it only for an incomplete report. A name is a request for help, never authorization or executable arguments.
- [ ] For an eligible queued worker with a live `continue` intention, include the blocker and server-issued work reference in its existing `BLOCKED` result. The continuation chooses a safe alternative or proposes the exact call. Validate the association against the claimed inbox rows, owning agent, root and current blocked attempt. Never infer permission from free text. Preserve existing handling for other blockers, inline returns and turns without a continuation.
- [ ] Persist the link using a nullable `blocked_subtask_id` on [`IntentionProposal`](../../nous/storage/models.py) and the next [SQL migration](../../sql/migrations/). Allow one live request per blocked attempt. Keep old rows unlinked. Record the continuation of the work in the new worker's existing metadata with the original subtask and proposal IDs. Enforce one resumed attempt per proposal with a partial unique index. Keep these fields server-owned. Apply the migration twice in a clean test database and verify that legacy proposals still execute.

### 4b. Resume ordinary workers and workflow nodes

- [ ] After the normal batch wake and continuation gate, read the linked proposal from storage. For `executed`, continue from the checkpoint with a minimal, safe receipt. Do not expose private output to a worker unable to read it. If the action completed the task, finish directly. Otherwise enqueue only the remaining work through [`SubtaskManager.create(session=...)`](../../nous/heart/subtasks.py). Preserve the original worker restrictions and charge the normal budgets. Publish the resume and consume the wake in the same fenced transaction. A lost claim or full queue must leave the wake recoverable.
- [ ] For DAG workers, intercept only eligible permission blocks before the generic failure branch. Reuse `awaiting_input` with `node_type=subtask`. Keep the DAG intention open. In one transaction, park the node and route a single blocker via a child continuation intention keyed by the blocked subtask ID. Use `record_result` and the normal owner flow. Leave ordinary DAG result delivery unchanged.
- [ ] Separate these parked workers from approval cards in `_poll_awaiting_input`, card cleanup and `_has_approval`. Preserve [`parked_clause`](../../nous/dag/store.py), cancellation, deadlines and token accounting. Before replacing a subtask ID, settle its usage as `_account_before_retry` does. On confirmed execution, compare the live DAG, node status and original subtask ID before releasing just this node through normal dispatch. Keep the checkpoint until launch commits. Preserve the original completion test and all successful predecessors. A second tick must see the transition already applied.
- [ ] Recheck the blocked attempt before `claim_execution` and again at resume. A cancelled DAG, a replaced node attempt or a stopped goal invalidates its pending action even when the root is still live. If the call already started, record its real outcome and suppress further work. Never treat an ordinary DAG “proceed” answer as tool approval.
- [ ] Close every wait. Missing owner route, denied request, expired deadline, exhausted budget, cancellation or a continuation that cannot stage a request must produce a bounded replan or an explicit terminal reason. An uncertain external outcome requires reconciliation. Repeated identical blockers must stop with the recorded reason. Never auto-approve a timeout.

**Pass when** a two-step workflow completes its first step once, parks the second without occupying a worker, survives restart, executes one approved call and finishes the remainder once. Verify cancellation before execution, rejection, queue saturation, sibling progress, concurrent recovery and a crash after sending but before settlement.

## Verification and rollout

Use the repository's isolated PostgreSQL test setup with `NOUS_TEST_DB=postgres`, `NOUS_LIVE_LLM=0` and fake delivery tools. Add the failing case for each change before implementing it. Run the corresponding suites after each merge.

| Change | Tests under `tests/` |
|---|---|
| 1 | `test_f099_phase2d_propose.py`, `test_tool_guard_runner.py`, `test_heartbeat_dynamic.py`, `test_fix_a_dag_check_disable.py` |
| 2 | `test_f099_phase2d_actions.py`, `test_f099_phase2d_decisions.py`, `test_f099_phase2c_commit.py` |
| 3 | `test_worker_options_spawn.py`, `test_worker_options_dag.py`, `test_worker_options_runner.py`, `test_goal_grant_policy.py` |
| 4 | `test_f061_subtask_executor.py`, `test_f099_phase2b_routing.py`, `test_dag_orchestrator.py`, `test_dag_approval_e2e.py`, `test_goal_teams_run_cap.py`, `test_team_review_runs.py` |

Ship 4a before 4b. Apply additive schema changes first. Deploy readers that recognize parked workers before enabling writers across all processes. During rollback, stop creating new waits, drain or explicitly close existing waits, then roll back readers. Retain proposal and ledger history. Update [the tool reference](../../docs/reference/agent-tools.md) with the new report fields and owner-visible behavior.
