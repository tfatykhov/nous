"""Revisioned owner choices. Use one immutable address for the lifetime of a sealed key."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import get_args

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select, text

from nous import worker_options
from nous.llm import openai_compat as compat
from nous.llm import plan_session, provider_log
from nous.llm.capabilities import claude_effort, effort
from nous.llm.jobs import (
    EXPLICIT_BACKUP,
    GROUPS,
    INHERIT,
    JOBS,
    LABELS,
    LIMITS,
    LOOPS,
    MEDIA_JOBS,
    SETTING,
    STOPS,
    TOOL_JOBS,
    Effort,
    Model,
    Profile,
    Server,
    plan_group,
    plan_groups,
    requirements,
)
from nous.security.credential_cipher import KeyFile, SecretUnavailable, aad_fields
from nous.storage.models import AutonomySettingLog, DAGNode, ExecutionDAG, Schedule, Subtask

log = logging.getLogger(__name__)


class Seed(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NOUS_MODEL_SERVER_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )
    name: str = "home"
    url: str = ""
    key: SecretStr = SecretStr("")
    model: str = ""


class Conflict(Exception):
    pass


class Directory:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.agent = settings.agent_id
        self.key_file = KeyFile(settings.mcp_client_key_file)
        self.claude = bool(settings.anthropic_api_key or settings.anthropic_auth_token)
        self.defaults = {job: getattr(settings, field) for job, field in SETTING.items()}
        self.limits = {
            job: getattr(settings, field) / (1000 if job == "critic" else 1) for job, field in LIMITS.items()
        }
        self.limits.update(brief_judge=30, outside_judge=60, goal_help=40)
        self.revision = 0
        self.invalid = False
        self.start_retention = None
        self.retention_task = None
        self.profile = Profile()
        self.sealed = {}
        self.probes = {}
        self.refused_effort = set()
        self.lock = asyncio.Lock()
        self.events = set()
        self.seed = Seed()
        self.search = None

    async def load(self, *, seed_environment=True):
        async with self.db.session() as s:
            row = (
                (
                    await s.execute(
                        text("SELECT * FROM nous_system.model_providers WHERE agent_id=:agent"), {"agent": self.agent}
                    )
                )
                .mappings()
                .first()
            )
        if row:
            try:
                p = Profile.model_validate(row.profile)
                if not isinstance(row.probes, dict) or not isinstance(row.credentials, dict):
                    raise ValueError()
                if (
                    any(not p.server(m.server) for m in p.models)
                    or any(
                        not isinstance(v, dict)
                        or (v.get("seconds") is not None and not isinstance(v["seconds"], (float, int)))
                        for v in row.probes.values()
                    )
                    or any(
                        not isinstance(v, list) or (v != ["environment"] and len(v) != 3)
                        for v in row.credentials.values()
                    )
                ):
                    raise ValueError()
            except (ValueError, TypeError):
                self.invalid = True
                log.warning("Saved model settings are incompatible. Using the original Claude settings.")
            else:
                self.publish(row.revision, p, row.credentials, row.probes)
        elif seed_environment and self.seed.url:
            seed = self.seed
            name = seed.model or self.settings.model.removeprefix(seed.name + "/")
            server = Server(name=seed.name, address=seed.url)
            model = Model(server=seed.name, name=name)
            profile = Profile(servers=[server], models=[model], default=model.id)
            await self.save(0, profile, {}, test_new=False, bootstrap=True)
        self.settings._model_providers = self

    def limit(self, job, profile=None):
        p = profile or self.profile
        parent = "promise_gate_classifier" if job.startswith("promise_") else job
        return p.choice(parent).timeout or self.limits.get(parent)

    def sources(self, job):
        """Ordered keys in the profile. Only explicit parent jobs outrank a page default."""
        yield job
        yield JOBS[job]
        parent = INHERIT.get(job)
        if parent:
            yield parent
        yield "default"
        if job == "dag_summary":
            yield "Conversation"  # Existing group selections also cover workflow summaries.
        if parent and JOBS[parent] != JOBS[job]:
            yield JOBS[parent]
        if not self.standard_job(job):
            yield "subtask"
            if JOBS[job] != "Work" and JOBS.get(parent) != "Work":
                yield "Work"

    def standard_job(self, job):
        if job in ("team_lead", "reflection", "dag_summary", "mcp"):
            return "chat"
        job = INHERIT.get(job, job)
        return job if self.defaults.get(job) else None

    def standard(self, job, p):
        key = self.standard_job(job) or "subtask"
        current = self.defaults[key]
        if key == "subtask" and not p.available(current or "", self.claude):
            return self.defaults["chat"]
        return current

    @staticmethod
    def _unsupported(job, target, probes):
        if target.startswith("ChatGPT/") and not plan_group(job):
            return "use ChatGPT"
        for feature in requirements(job):
            if probes.get(target, {}).get(feature) is False:
                return {"tools": "call tools", "images": "read images", "schema": "use the required form"}[feature]
        return None

    def incompatible(self, job, target, p, probes):
        if self.stays_home(job, p, probes) and not p.local(target):
            return "stay at home"
        return self._unsupported(job, target, probes)

    def resolve(self, job, p, probes):
        for key in self.sources(job):
            target = p.default if key == "default" else p.choice(key).model
            if target and not self.incompatible(job, target, p, probes):
                return target, key
        return self.standard(job, p), "standard"

    def selected(self, job, profile=None):
        return self.resolve(job, profile or self.profile, self.probes)[0]

    def plan(self, profile):
        plan = plan_session.summary()
        profile._plan = tuple("ChatGPT/" + m["slug"] for m in plan.get("models", []))
        return plan

    def publish(self, revision, profile, sealed, probes):
        self.plan(profile)
        self.profile, self.revision, self.sealed, self.probes = profile, revision, sealed, probes
        for job, field in SETTING.items():
            value, source = self.resolve(job, profile, probes)
            # Empty means "as the workers". Keep it only while the workers use this model too.
            if source == "standard" and (self.defaults[job] or value == self.selected("subtask", profile)):
                value = self.defaults[job]
            setattr(
                self.settings,
                ("_" if isinstance(getattr(type(self.settings), field, None), property) else "") + field,
                value,
            )
        for job, field in LIMITS.items():
            setattr(self.settings, field, self.limit(job) * (1000 if job == "critic" else 1))

    def stays_home(self, job, profile=None, probes=None):
        p = profile or self.profile
        if job in {"dream_night", "dream_picker", "wide_picker", "shelf_life", "later_news", "night_question"}:
            return p.choice("Memory").local_only
        own, group = p.choice(job), p.choice(JOBS.get(job, ""))
        if own.local_only or group.local_only:
            return True
        parent = INHERIT.get(job)
        if not parent or own.model:
            return False
        # An eligible group model precedes the parent. If it is skipped, the parent still owns the route.
        if group.model and not self._unsupported(job, group.model, self.probes if probes is None else probes):
            return False
        return self.stays_home(parent, p, probes)

    def lookup(self, target):
        model = self.profile.model(target)
        if not model or not self.profile.available(target, self.claude):
            raise compat.ProviderError("Model unavailable")
        return self.profile.server(model.server), model

    def aad(self, server):
        return aad_fields(self.agent, server.name, server.address, "model-provider")

    def key(self, server, sealed=None):
        parts = (self.sealed if sealed is None else sealed).get(server.name)
        if not parts:
            return ""
        if parts == ["environment"]:
            if server.name == self.seed.name and server.address == self.seed.url.rstrip("/") and self.seed.key:
                return self.seed.key.get_secret_value()
            raise compat.ProviderError("The environment key is unavailable at this address")
        box = self.key_file.box()
        if not box:
            raise compat.ProviderError("Stored key unavailable")
        kid, nonce, cipher = parts
        try:
            return box.open(self.aad(server), kid, base64.b64decode(nonce), base64.b64decode(cipher)).decode()
        except SecretUnavailable:
            raise compat.ProviderError("Stored key unavailable") from None

    def credentials(self, p, changes):
        out = {}
        for server in p.servers:
            old = self.profile.server(server.name)
            if server.name not in changes:
                if old and old.address == server.address and server.name in self.sealed:
                    out[server.name] = self.sealed[server.name]
                continue
            key = changes[server.name]
            if not key:
                continue
            if (
                not isinstance(key, str)
                or not key.isascii()
                or not key.isprintable()
                or not key.strip()
                or len(key) > 8192
            ):
                raise Conflict("Enter a valid key.")
            box = self.key_file.box()
            if not box:
                raise Conflict("Set the host credential file before saving a key.")
            kid, nonce, cipher = box.seal(self.aad(server), key.encode())
            out[server.name] = [kid, base64.b64encode(nonce).decode(), base64.b64encode(cipher).decode()]
        return out

    async def stored(self):
        """Only identities, never task text."""
        refs = [("Frame " + name, target) for name, target in self.settings.frame_default_models.items()]
        refs.extend(("Worker list", target) for target in self.settings.worker_models)
        async with self.db.session() as s:
            for label, query in (
                (
                    "Schedule",
                    select(Schedule.id, Schedule.model).where(
                        Schedule.agent_id == self.agent, Schedule.active, Schedule.model.is_not(None)
                    ),
                ),
                (
                    "Task",
                    select(Subtask.id, Subtask.model).where(
                        Subtask.agent_id == self.agent,
                        Subtask.status.in_(["pending", "running", "queued"]),
                        Subtask.model.is_not(None),
                    ),
                ),
                (
                    "Workflow step",
                    select(DAGNode.id, DAGNode.model)
                    .join(ExecutionDAG, DAGNode.dag_id == ExecutionDAG.id)
                    .where(
                        ExecutionDAG.agent_id == self.agent,
                        DAGNode.status.in_(["pending", "ready", "running", "blocked"]),
                        DAGNode.model.is_not(None),
                    ),
                ),
            ):
                refs.extend((label + " " + str(row.id)[:8], row.model) for row in await s.execute(query) if row.model)
        return refs

    def fallback(self, job, target, p=None, probes=None):
        p = p or self.profile
        probes = self.probes if probes is None else probes
        c = p.choice(job)
        group = p.choice(JOBS.get(job, ""))
        backup = c.fallback or group.fallback
        if backup and backup != "stop" and self.incompatible(job, backup, p, probes):
            backup = ""
        if not backup and job not in EXPLICIT_BACKUP and "/" in target and not target.startswith("ChatGPT/"):
            # The plan is never an implicit backup, even when it is the page default.
            for candidate in (p.default, p.choice("Conversation").model, self.defaults["chat"]):
                if not candidate or candidate.startswith("ChatGPT/") or self.incompatible(job, candidate, p, probes):
                    continue
                backup = candidate
                break
        if not backup or backup in ("stop", target) or not p.available(backup, self.claude):
            return None
        limit = self.limit(job, p)
        if limit and sum(probes.get(t, {}).get("seconds") or 0 for t in (target, backup)) >= limit:
            return None
        return backup

    async def validate(self, p, probes):
        self.plan(p)
        if len({s.name for s in p.servers}) != len(p.servers) or len({m.id for m in p.models}) != len(p.models):
            raise Conflict("Use a different name for each server and each model on it.")
        for server in p.servers:
            if server.name == "claude" or server.free and not compat.home(server.address):
                raise Conflict("Use a private address for a free home server and a name other than claude.")
        for model in p.models:
            if (
                not p.server(model.server)
                or len(model.id) > 100
                or model.output
                and model.context
                and model.output > model.context
            ):
                raise Conflict("Check the server, model name and answer size.")
        claude_off = not (self.claude and p.claude)
        for job, c in p.choices.items():
            if job == "browser_task" and not (c.model or c.fallback or c.timeout or c.local_only):
                continue  # Its toolset requires a dedicated Claude model.
            if c.effort and job not in JOBS:
                raise Conflict("Choose effort for an individual job.")
            if job == "embedding" and not (c.model or c.fallback or c.timeout):
                # Search owns the model and rebuild. Only its network policy lives here.
                continue
            if c.model == "stop" or job not in JOBS and job not in GROUPS or c.timeout and job not in LIMITS:
                raise Conflict("Unknown job or time limit.")
            for target in (c.model, c.fallback):
                if job in JOBS and target and target != "stop":
                    reason = self.incompatible(job, target, p, probes)
                    if reason:
                        raise Conflict(f"Choose a model that can {reason} for {LABELS.get(job, job)}.")
                if target and target != "stop" and not p.available(target, self.claude):
                    raise Conflict("Choose an available model for " + LABELS.get(job, job.replace("_", " ")) + ".")
        missing = []
        for label, target in await self.stored():
            if claude_off and target.startswith("claude-") and "/" not in target:
                continue
            if self.profile.available(target, self.claude) and not p.available(target, self.claude):
                missing.append(label)
        if p.default and not p.available(p.default, self.claude):
            missing.append("Default")
        for job in JOBS:
            target, _ = self.resolve(job, p, probes)
            label = LABELS.get(job, job.replace("_", " "))
            c = p.choice(job)
            if (
                target != "auto"
                and not (claude_off and target.startswith("claude-"))
                and self.profile.available(self.selected(job), self.claude)
                and not p.available(target, self.claude)
            ):
                missing.append(label)
            if (
                job == "goal_review"
                and c.model
                and self.settings.worker_models
                and c.model not in self.settings.worker_models
            ):
                raise Conflict("Choose a model on the permitted worker list for goal review.")
            if self.stays_home(job, p, probes) and not p.local(target):
                raise Conflict("Choose a home model for " + label + ".")
            second = self.fallback(job, target, p, probes)
            if c.fallback and c.fallback != "stop" and not second:
                raise Conflict("Choose a different backup within the time and network limits for " + label + ".")
        if missing:
            raise Conflict("Choose replacements first for " + ", ".join(missing) + ".")

    async def save(self, revision, p, changes, *, retest=None, test_new=True, bootstrap=False, actor="owner"):
        async with self.lock:
            if self.invalid:
                raise Conflict("Saved model settings need repair before editing.")
            if revision != self.revision:
                raise Conflict("Models changed. Reload the page.")
            await self.validate(p, {})
            sealed = self.credentials(p, changes)
            if bootstrap and self.seed.key:
                sealed[self.seed.name] = ["environment"]
            probes = {}
            for model in p.models:
                server = p.server(model.server)
                old = self.profile.server(model.server)
                if old and old.address == server.address and model.server not in changes and model.id in self.probes:
                    probes[model.id] = self.probes[model.id]
                if test_new and server.enabled and model.enabled and (model.id == retest or model.id not in probes):
                    probes[model.id] = await compat.probe(server, model.name, self.key(server, sealed))
            await self.validate(p, probes)
            if self.search:
                await self.search.validate_servers(p)
            async with self.db.session() as s:
                result = await s.execute(
                    text("""
                    INSERT INTO nous_system.model_providers(agent_id,revision,profile,credentials,probes)
                    VALUES(:agent,:rev+1,CAST(:profile AS jsonb),CAST(:credentials AS jsonb),CAST(:probes AS jsonb))
                    ON CONFLICT(agent_id) DO UPDATE SET revision=excluded.revision,profile=excluded.profile,
                      credentials=excluded.credentials,probes=excluded.probes WHERE model_providers.revision=:rev
                    RETURNING revision
                """),
                    dict(
                        agent=self.agent,
                        rev=revision,
                        profile=p.model_dump_json(exclude_defaults=True),  # An older version can read this.
                        credentials=json.dumps(sealed),
                        probes=json.dumps(probes),
                    ),
                )
                if not result.scalar():
                    raise Conflict("Models changed. Reload the page.")
                if not bootstrap:
                    old = self.profile
                    changed = [
                        field
                        for field in ("default", "effort", "claude", "chatgpt", "servers", "models")
                        if getattr(old, field) != getattr(p, field)
                    ]
                    changed += [
                        LABELS.get(k, k.replace("_", " "))
                        for k in sorted(p.choices.keys() | old.choices.keys())
                        if old.choice(k) != p.choice(k)
                    ]
                    if changes:
                        changed.append("server credentials")
                    if retest:
                        changed.append("model test")
                    s.add(
                        AutonomySettingLog(
                            agent_id=self.agent,
                            key="models",
                            actor=actor,
                            old_value=f"Revision {revision}",
                            new_value=f"Revision {revision + 1} — " + (", ".join(changed) or "saved"),
                        )
                    )
                await s.commit()
            self.publish(revision + 1, p, sealed, probes)
            if self.start_retention and self.retention_task is None:
                self.retention_task = self.start_retention()

    def note(self, job, target, backup, reason, group):
        if backup and ("/" in target or "/" in backup):
            provider_log.write(
                f"Backup job={provider_log.name(job)} {provider_log.name(target)} -> {provider_log.name(backup)}"
            )

        async def record():
            try:
                async with asyncio.timeout(3), self.db.session() as s:
                    await s.execute(
                        text("""INSERT INTO nous_system.model_route_events
                        (agent_id,purpose,model,fallback,reason,group_id)
                        VALUES(:agent,:job,:model,:backup,:reason,:group_id)"""),
                        dict(agent=self.agent, job=job, model=target, backup=backup, reason=reason, group_id=group),
                    )
                    await s.commit()
            except Exception:
                log.warning("Could not record model failure for %s", job)

        task = asyncio.create_task(record())
        self.events.add(task)
        task.add_done_callback(self.events.discard)

    async def drain(self):
        if self.events:
            await asyncio.gather(*list(self.events))

    def _efforts(self, target):
        """Give the editor the same translations as the wire, including tool-dependent limits."""
        from nous.api.model_caps import is_legacy_haiku, runner_effort

        sent = runner_effort(target, self.settings.effort)
        levels = [level for level in get_args(Effort) if level]
        if "/" not in target:
            return dict({k: claude_effort(target, k) for k in levels}, runner=sent, utility=sent, simple=None)

        server, _, model = target.partition("/")
        address = None if server == "ChatGPT" else self.profile.server(server).address
        if (address, model) in self.refused_effort:
            return {}
        mode = self.settings.thinking_mode
        utility = {"output_config": {"effort": sent}} if sent else {}
        loop = utility.copy()
        if mode != "off" and not is_legacy_haiku(target):
            loop["thinking"] = {"type": "adaptive" if mode == "adaptive" else "enabled"}

        def options(tools):
            data = {"model": model, "tools": tools}
            result = {k: effort({}, data, address, mode, choice=k) for k in levels}
            result["runner"] = effort(loop, data, address, mode)
            return result

        result = options(False)
        with_tools = options(True)
        if result != with_tools:
            result["tools"] = with_tools
        result["utility"] = effort(utility, {"model": model}, address, mode)
        result["simple"] = effort({}, {"model": model}, address, mode)
        return result

    async def summary(self):
        await self.drain()
        async with self.db.session() as s:
            totals = {
                row.purpose: dict(row._mapping)
                for row in await s.execute(
                    text("""
              SELECT purpose,count(*) FILTER(WHERE reason NOT LIKE 'Small context%') AS failures,
              count(*) FILTER(WHERE reason='Timed out') AS timeouts,count(fallback) AS fallbacks,
              count(*) FILTER(WHERE reason LIKE 'Small context%') AS trimmed FROM nous_system.model_route_events
              WHERE agent_id=:agent AND at>=now()-interval '24 hours' GROUP BY purpose
            """),
                    {"agent": self.agent},
                )
            }
            recent = [
                dict(r._mapping)
                for r in await s.execute(
                    text("""
              SELECT at::text AS at,purpose,model,fallback,reason FROM nous_system.model_route_events
              WHERE agent_id=:agent AND reason NOT LIKE 'Small context%' ORDER BY at DESC LIMIT 100
            """),
                    {"agent": self.agent},
                )
            ]
        p = self.profile
        plan = self.plan(p)
        choices = []
        for job, group in JOBS.items():
            target = self.selected(job)
            seconds = self.probes.get(target, {}).get("seconds")
            limit = self.limit(job)
            choices.append(
                dict(
                    id=job,
                    group=group,
                    label=LABELS.get(job, job.replace("_", " ").capitalize()),
                    model=target,
                    standard=self.standard(job, p),
                    sources=list(self.sources(job)),
                    planGroup=plan_group(job),
                    planGroups=plan_groups(job),
                    inherits=INHERIT.get(job),
                    requires=requirements(job),
                    available=(target == "auto" and self.claude and p.claude) or p.available(target, self.claude),
                    backup=self.fallback(job, target),
                    explicitBackup=job in EXPLICIT_BACKUP,
                    limit=limit,
                    adjustable=job in LIMITS,
                    seconds=seconds,
                    needsTools=job in TOOL_JOBS,
                    effortSource="runner"
                    if job in LOOPS - MEDIA_JOBS
                    else "utility"
                    if job in ("reflection", "compaction", "action_gate")
                    else "simple",
                    effect=STOPS.get(job, "The job ends without a result."),
                    counts=totals.get(job, {}),
                )
            )
        missing = [
            label + " needs " + target
            for label, target in await self.stored()
            if not p.available(target, self.claude)
            and not (target.startswith("claude-") and "/" not in target and not (self.claude and p.claude))
        ]
        seed = self.seed
        ignored = bool(
            seed.url
            and (
                not p.server(seed.name)
                or seed.url.rstrip("/") != p.server(seed.name).address
                or seed.model
                and seed.name + "/" + seed.model != p.default
            )
        )
        claude_models = sorted(
            set(worker_options.model_choices(self.settings))
            | {v for v in self.defaults.values() if v and v.startswith("claude-")}
        )
        targets = {v for v in claude_models if "/" not in v} | set(p._plan) | {m.id for m in p.models}
        return dict(
            revision=self.revision,
            plan=plan,
            invalid=self.invalid,
            profile=p.model_dump(),
            keys=list(self.sealed),
            standard=self.defaults["chat"],
            homeServers=[s.name for s in p.servers if compat.home(s.address)],
            canStoreKeys=bool(self.key_file.box()),
            probes=self.probes,
            claude=self.claude,
            claudeModels=claude_models,
            hostEffort=self.settings.effort,
            efforts={target: self._efforts(target) for target in targets},
            jobs=choices,
            missing=missing,
            ignored=ignored,
            events=recent,
            search=await self.search.summary() if self.search else None,
            textOnly=not self.search.live if self.search else not self.settings.openai_api_key,
            browser=self.settings.browser_task_model,
            judge=self.settings.outside_judge_jev_model,
            review=self.settings.goal_review_model,
            embedding=self.search.live.model if self.search else self.settings.embedding_model,
        )

    async def discover(self, name):
        label = "List models " + provider_log.name(name)
        with provider_log.warn_on_failure(label):
            models = await self._discover(name)
        provider_log.write(f"{label} count={len(models)}")
        return models

    async def _discover(self, name):
        server = self.profile.server(name)
        if not server or not server.enabled:
            raise Conflict("Enable this server first.")
        async with asyncio.timeout(15):
            result = await compat.request(server.address, self.key(server), "/models")

        def amount(value, scale=1):
            try:
                n = float(value) * scale
                return n if 0 <= n < 1e10 else None
            except (ValueError, TypeError):
                return None

        out = []
        for row in result.get("data", [])[:2000]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            meta = row.get("meta")
            context = row.get("context_length") or row.get("max_model_len")
            if not context and isinstance(meta, dict):
                context = meta.get("n_ctx")
            price = row.get("pricing") or {}
            top = row.get("top_provider") or {}
            try:
                model = Model(
                    server=name,
                    name=row["id"].removeprefix("models/"),
                    context=amount(context),
                    output=amount(row.get("max_output_tokens") or top.get("max_completion_tokens")),
                    input_price=amount(price.get("prompt"), 1e6),
                    output_price=amount(price.get("completion"), 1e6),
                )
            except (AttributeError, ValueError):
                continue
            if len(model.id) <= 100:
                existing = self.profile.model(model.id)
                if existing and existing.context:
                    model.context = existing.context
                out.append(model.model_dump())
        return out
