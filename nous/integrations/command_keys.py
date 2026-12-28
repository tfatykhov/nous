"""Owner-managed command credentials. Decrypt only the names selected for a single invocation."""

import base64
import copy
import json
import os
import re
from urllib.parse import quote, quote_plus

from sqlalchemy import func, select

from nous.api.execution_context import is_background_session
from nous.brain.intentions import AUTHORITY_OWNER
from nous.integrations.command_accounts import KeyProblem, command_keys_isolated
from nous.security.credential_cipher import SecretUnavailable, aad_fields
from nous.storage.models import CommandKey
from nous.utils import AGENT_COMMAND_ENV

NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
RESERVED = ("PG", "LD_", "DYLD_", "PYTHON", "NODE_", "GIT_", "NOUS_", "DB_")
PARAMETER = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Optional saved key names for this command's environment. Never request a value. "
        "Nothing keeps running after a keyed command, even if detached. "
        "Keyed Python has no recall, learn_fact, db_query or other Nous functions."
    ),
}


def validate(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise KeyProblem("Use 2 to 64 uppercase letters, digits or underscores, starting with a letter.")
    if (
        name in AGENT_COMMAND_ENV
        or name.startswith(RESERVED)
        or name in {"BASH_ENV", "ENV", "IFS"}
        or name in os.environ
    ):
        raise KeyProblem("That name is reserved by the host.")


def scrub(text, values):
    """Search the complete output. Match longer secrets before overlapping shorter ones."""
    if not values:
        return text
    replacements = {}
    for name, value in values.items():
        raw = value.encode()
        forms = {
            value,
            quote(value),
            quote(value, safe=""),
            quote_plus(value),
            json.dumps(value)[1:-1],
            json.dumps(value, ensure_ascii=False)[1:-1],
            repr(value)[1:-1],
        }
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            encoded = encode(raw).decode()
            forms.update((encoded, encoded.rstrip("=")))
        for encoded in tuple(forms):
            forms.add(re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), encoded))
        for form in forms:
            replacements[form] = f"[key {name}]"
    # Avoid putting plaintext patterns into the process-wide regular expression cache.
    for form in sorted(replacements, key=len, reverse=True):
        text = text.replace(form, replacements[form])
    return text


class CommandKeys:
    def __init__(self, db, agent, keyfile):
        self.db, self.agent, self.keyfile = db, agent, keyfile
        self.catalog = {}

    def box(self):
        box = self.keyfile.box()
        if not box:
            raise KeyProblem("Configure the host credential key file before saving or using keys.")
        return box

    def aad(self, name):
        return aad_fields(self.agent, name, "", "command")

    async def listing(self):
        async with self.db.session() as session:
            rows = (
                await session.execute(
                    select(
                        CommandKey.name,
                        CommandKey.purpose,
                        CommandKey.unattended,
                        CommandKey.added_at,
                        CommandKey.last_used,
                    )
                    .where(CommandKey.agent_id == self.agent)
                    .order_by(CommandKey.name)
                )
            ).all()
        self.catalog = {r.name: (r.purpose, r.unattended) for r in rows}
        return [
            dict(
                name=r.name,
                purpose=r.purpose,
                unattended=r.unattended,
                added=r.added_at.isoformat(),
                last_used=r.last_used.isoformat() if r.last_used else None,
            )
            for r in rows
        ]

    async def change(self, name, body, method):
        if not isinstance(body, dict) or body.keys() - {"purpose", "value", "unattended"}:
            raise KeyProblem("Use the fields shown on the Keys page.")
        async with self.db.session() as session, session.begin():
            row = await session.get(CommandKey, (self.agent, name), with_for_update=True)
            if method != "POST" and not row:
                raise KeyProblem("There is no key with that name.")
            if method == "DELETE":
                await session.delete(row)
            else:
                validate(name)
                if method == "POST" and row:
                    raise KeyProblem("This name is already in use. Choose Replace to change the key.")
                purpose, unattended = body.get("purpose"), body.get("unattended", False)
                if not isinstance(purpose, str) or not 1 <= len(purpose.strip()) <= 240 or type(unattended) is not bool:
                    raise KeyProblem("Describe the purpose in 1 to 240 characters and choose when to allow use.")
                box = self.box()
                if not row:
                    row = CommandKey(agent_id=self.agent, name=name)
                    session.add(row)
                row.purpose, row.unattended = purpose.strip(), unattended
                if method == "POST" or "value" in body:
                    value = body.get("value")
                    if not isinstance(value, str) or not 8 <= len(value) <= 8192 or "\x00" in value:
                        raise KeyProblem("Enter a key with 8 to 8192 characters and no null bytes.")
                    if scrub(row.purpose, {name: value}) != row.purpose or value in name:
                        raise KeyProblem("Keep the key out of its name and purpose.")
                    row.key_id, row.nonce, row.ciphertext = box.seal(self.aad(name), value.encode())
                    row.last_used = None
                else:
                    try:
                        current = box.open(self.aad(name), row.key_id, row.nonce, row.ciphertext).decode()
                    except SecretUnavailable:
                        raise KeyProblem("Replace this key before editing its purpose.") from None
                    if scrub(row.purpose, {name: current}) != row.purpose:
                        raise KeyProblem("Keep the key out of its purpose.")

    @staticmethod
    def owner_chat(ctx):
        if ctx.box is not None or ctx.team_task is not None:
            raise KeyProblem("Team tasks cannot use command keys.")
        own = (
            ctx.kind == "interactive"
            and ctx.authority == AUTHORITY_OWNER
            and not ctx.suggested_step
            and not is_background_session(ctx.session_id)
            and not ctx.intention_id
            and not ctx.mail.opened
            and ctx.mail.allowed is None
        )
        if not own and ctx.kind not in {
            "subtask",
            "scheduled",
            "background",
            "dag_node",
            "continuation",
            "approved_action",
        }:
            raise KeyProblem("Keys are only available in chat and approved background work.")
        return own

    def describe(self, tools, ctx):
        if not self.catalog:
            return tools
        try:
            own = self.owner_chat(ctx)
        except KeyProblem:
            return tools
        available = [f"{name} ({purpose})" for name, (purpose, unattended) in self.catalog.items() if own or unattended]
        if not available:
            return tools
        offered = []
        for tool in tools:
            if tool["name"] in {"bash", "run_python"} and "keys" in tool.get("input_schema", {}).get("properties", {}):
                tool = copy.deepcopy(tool)
                tool["input_schema"]["properties"]["keys"]["description"] += (
                    " Available names and purposes: " + ", ".join(available)
                )
            offered.append(tool)
        return offered

    async def take(self, names, ctx):
        if not isinstance(names, list) or not names:
            raise KeyProblem("Choose key names from the Keys page.")
        for name in names:
            validate(name)
        own = self.owner_chat(ctx)
        if not command_keys_isolated():
            raise KeyProblem("Using keys requires isolated command users. Check NOUS_COMMAND_USER and the image.")
        box = self.box()
        values = {}
        async with self.db.session() as session, session.begin():
            for name in sorted(set(names)):
                row = await session.get(CommandKey, (self.agent, name), with_for_update=True)
                if row is None:
                    raise KeyProblem(f"Unknown key {name}.")
                if not own and not row.unattended:
                    raise KeyProblem(f"{name} is only available in your chat.")
                try:
                    values[name] = box.open(self.aad(name), row.key_id, row.nonce, row.ciphertext).decode()
                except SecretUnavailable:
                    raise KeyProblem("The host cannot open this key. Check the credential key file.") from None
                row.last_used = func.now()
        return values
