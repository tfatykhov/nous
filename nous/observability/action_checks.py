"""Advisory observations at the point a tool acts. Only fixed categories leave the check."""

import asyncio
import hashlib
import re
import time
from contextlib import suppress
from datetime import UTC, datetime

from sqlalchemy import text

from nous.observability.deletions import deletion
from nous.observability.recording import BoundedWriter
from nous.observability.tool_calls import work_kind_for

_INSERT = text("""
    INSERT INTO nous_system.action_checks
    (agent_id, checked_at, kind, verdict, reason, work_kind, outcome, duration_ms, tool_call_id)
    VALUES (:agent, :at, :kind, :verdict, :reason, :work, :outcome, :ms, :link)
""")

# Only explicit artifact links tie a promise to a send. A schedule's last automatic fire
# deactivates it before the worker runs, so inactivity alone is ambiguous on that fire.
_EVIDENCE = text("""
    SELECT
      EXISTS (SELECT 1 FROM brain.commitments WHERE agent_id=:agent
        AND status NOT IN ('open','backed','proposed')
        AND (artifact_kind, artifact_id) IN (('dag',:dag), ('subtask',:task), ('intention',:root),
            ('intention',:intent), ('schedule',:schedule), ('proposal',:proposal), ('job',:run))),
      (SELECT CASE WHEN active THEN 'active'
                   WHEN fire_count > 0 AND (schedule_type='once' OR fire_count >= max_fires) THEN 'final'
                   ELSE 'closed' END FROM heart.schedules WHERE agent_id=:agent AND id=CAST(:schedule AS uuid)),
      (SELECT g.state FROM brain.goal_sessions s JOIN brain.goals g ON g.id=s.goal_id AND g.agent_id=s.agent_id
        WHERE s.agent_id=:agent AND (s.root_id=CAST(:root AS uuid) OR s.first_subtask_id=CAST(:task AS uuid))
        LIMIT 1),
      (SELECT arguments FROM brain.intention_proposals WHERE agent_id=:agent
        AND id=CAST(:proposal AS uuid) AND tool='send_email' AND state='executing')
""")


def _key(ctx, msg):
    # Bounded, process-local equality only. Ignore generated message IDs and MIME boundaries.
    job = ctx.run_id or ctx.dag_id or ctx.root_intention_id or ctx.subtask_id or ctx.proposal_id
    if not job:
        return None
    digest = hashlib.sha256()
    for header in ("From", "To", "Cc", "Subject"):
        digest.update(repr(msg[header]).encode())
    for part in msg.walk():
        if not part.is_multipart():
            digest.update(repr((part.get_content_type(), part.get_filename())).encode())
            digest.update(hashlib.sha256(part.get_payload(decode=True)).digest())
    return job, digest.digest()


class ActionWatch:
    def __init__(self, db, settings):
        self.db, self.settings = db, settings
        self.writer = BoundedWriter("action_checks", concurrency=2, timeout_s=3)
        self.sent = {}

    async def sweep(self):
        async with self.db.session() as session:
            await session.execute(
                text(
                    "DELETE FROM nous_system.action_checks WHERE agent_id=:agent "
                    "AND checked_at < now() - interval '60 days'"
                ),
                {"agent": self.settings.agent_id},
            )
            await session.commit()

    async def retain(self):
        while True:
            with suppress(Exception):
                await self.sweep()
            await asyncio.sleep(86400)

    def attempt(self, name, ctx, args, granted):
        if name in ("send_email", "bash", "box_run", "run_python") or name.startswith("mcp__"):
            return Attempt(self, ctx, args, granted)


class Attempt:
    def __init__(self, watch, ctx, args, granted):
        self.watch, self.ctx, self.args, self.granted = watch, ctx, args, granted
        self.key = self.note = None

    async def email(self, msg, recipients, allowlist):
        c = self.ctx
        settings = self.watch.settings
        self.key = await asyncio.to_thread(_key, c, msg)
        if self.key in self.watch.sent:
            return "stop", "duplicate"
        ids = dict(
            dag=c.dag_id,
            task=c.subtask_id,
            root=c.root_intention_id,
            intent=c.intention_id,
            schedule=c.schedule_id,
            proposal=c.proposal_id,
            run=c.run_id,
        )
        if c.kind == "scheduled" and not c.schedule_id:
            return "cannot_tell", "source_unknown"
        if any(ids.values()):
            params = {k: str(v) if v else None for k, v in ids.items()}
            async with self.watch.db.session() as session:
                closed, schedule, goal, approved = (
                    await session.execute(_EVIDENCE, dict(params, agent=settings.agent_id))
                ).one()
            if closed:
                return "stop", "commitment_closed"
            if schedule == "closed":
                return "stop", "schedule_closed"
            if goal and goal != "active":
                return "stop", "goal_closed"
            if c.proposal_id:
                if approved is None:
                    return "cannot_tell", "approval_unknown"
                fields = ("to", "cc", "subject", "body", "html_body", "attachments", "body_file", "html_body_file")
                if any(approved.get(k) != self.args.get(k) for k in fields):
                    return "stop", "changed"
                if any(approved.get(k) for k in fields[-3:]):
                    return "cannot_tell", "files_unknown"
            if c.schedule_id and schedule != "active":
                return "cannot_tell", "source_unknown"
            if c.proposal_id:
                return "allow", "approved"
        if c.kind == "approved_action":
            return "cannot_tell", "approval_unknown"
        named = {s.lower() for s in recipients}
        if named <= {s.lower() for s in settings.owner_addresses}:
            return "allow", "owner"
        if self.granted:
            return "cannot_tell", "tool_grant"
        return ("allow", "recipient_list") if named <= allowlist else ("stop", "recipient")

    async def command(self, code, **options):
        return await asyncio.to_thread(deletion, code, self.watch.settings.workspace_dir, self.ctx, **options)

    async def connected(self, name):
        if re.search(
            r"(delete|remove|trash|unlink).*?(file|folder|directory|document|attachment)|"
            r"(file|folder|directory|document|attachment).*?(delete|remove|trash|unlink)",
            name,
            re.I,
        ):
            return "cannot_tell", "remote_target"

    async def check(self, kind, inspect, *args, **kwargs):
        start = time.monotonic()
        at = datetime.now(UTC)
        try:
            task = asyncio.create_task(inspect(*args, **kwargs))
            try:
                done, _ = await asyncio.wait([task], timeout=0.08)
                if task.cancelled():
                    answer = "check_failed", "error"
                else:
                    answer = task.result() if done else ("check_failed", "timeout")
            finally:
                if not task.done():
                    task.cancel()
                    task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        except Exception:
            answer = "check_failed", "error"
        if answer:
            work = self.ctx.kind
            if self.ctx.team_task:
                work = "team_member"
            elif work not in ("scheduled", "approved_action"):
                work = work_kind_for(work)
            verdict, reason = answer
            self.note = dict(
                agent=self.watch.settings.agent_id,
                at=at,
                kind=kind,
                verdict=verdict,
                reason=reason,
                work=work,
                ms=int(1000 * (time.monotonic() - start)),
            )

    def finish(self, result, uncertain):
        self.args = self.ctx = None
        if not self.note:
            return
        outcome = "unknown" if uncertain or result is None else "error" if result.get("is_error") else "ran"
        self.note["outcome"] = outcome
        if self.key and outcome == "ran":
            sent = self.watch.sent
            sent[self.key] = True
            if len(sent) > 2048:
                del sent[next(iter(sent))]
        self.key = None
        if self.watch.settings.tool_call_log_enabled and result is not None:
            # Fall back to an unlinked note if the recorder drops this call.
            self.timer = asyncio.get_running_loop().call_later(35, self.flush)
        else:
            self.flush()

    def flush(self, link=None):
        if not self.note:
            return
        if timer := getattr(self, "timer", None):
            timer.cancel()
        params, self.note = dict(self.note, link=link), None

        async def write():
            async with self.watch.db.session() as session:
                await session.execute(_INSERT, params)
                await session.commit()

        self.watch.writer.submit(write)
