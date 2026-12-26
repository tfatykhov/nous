"""Single-owner ChatGPT registrations on the private owner volume.

Only the SSH helper can import. The dashboard can select, grant, pause and
disconnect, but has no API to read, supply or redirect bearer credentials.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import sys
import time
import uuid
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

from nous.llm.openai_compat import ProviderError
from nous.owner_login import DIRECTORY, OwnerFiles
from nous.security.credential_cipher import KeyFile, aad_fields
from nous.security.guarded_http import public_service_client

owner_request = ContextVar("plan_owner_request", default=None)
ISSUER = "https://auth.openai.com"
AUTH = ISSUER + "/api/accounts"
RESOURCE = "https://api.openai.com/v1"
FIELDS = aad_fields("owner", "ChatGPT", RESOURCE, "plan-registrations")
GROUPS = {"scheduled", "team", "checks", "memory"}
EXPIRED = {
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
    "token_revoked",
    "session_revoked",
}
MESSAGES = {
    "paused": "ChatGPT plan limit reached. Open Models and choose Manage usage before resuming.",
    "limited": "ChatGPT plan access was not granted. Sign in again from Models.",
    "ineligible": "ChatGPT plan access is unavailable for this account or workspace.",
    "offline": "Sign in to ChatGPT again from Models.",
}
UNAVAILABLE = "ChatGPT is temporarily unavailable. Try again later."


class PlanError(ProviderError):
    pass


def volume(create=False):
    if not os.getenv(DIRECTORY):
        raise PlanError("The private owner volume is unavailable.")
    root = OwnerFiles(Path(os.environ[DIRECTORY]))
    root.check()
    from nous.utils import command_user

    user = command_user()
    if user is None:
        # A docker exec process does not inherit the API's runtime
        # environment. Browser installations set nous-shell at startup.
        root.read()
    elif user.pw_uid == os.geteuid():
        raise PermissionError()
    files = OwnerFiles(root.root / "chatgpt")
    if create:
        files.root.mkdir(mode=0o700, exist_ok=True)
    return files


def cipher(files, create=False):
    files.check()
    if create and not files.key.exists() and not files.login.exists():
        with os.fdopen(os.open(files.key, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb") as key:
            key.write(base64.b64encode(secrets.token_bytes(32)))
            key.flush()
            os.fsync(key.fileno())
    for path in (files.key, files.login):
        if path == files.login and create and not path.exists():
            continue
        info = path.lstat()
        if path.is_symlink() or not path.is_file() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError()
    box = KeyFile(str(files.key)).box()
    if not box:
        raise PermissionError()
    return box


class Vault:
    def __init__(self, files, create=False):
        self.files = files
        self.box = cipher(files, create)
        if not files.login.exists() and create:
            self.data = dict(host=uuid.uuid4().urn, active=None, accounts={}, pending={}, revision=0)
        else:
            kid, nonce, ciphertext = json.loads(files.login.read_bytes())
            raw = self.box.open(FIELDS, kid, base64.b64decode(nonce), base64.b64decode(ciphertext))
            self.data = json.loads(raw)
        self.accounts = self.data["accounts"]

    def save(self):
        self.data["revision"] += 1
        kid, nonce, body = self.box.seal(FIELDS, json.dumps(self.data).encode())
        self.files._write([kid, base64.b64encode(nonce).decode(), base64.b64encode(body).decode()])

    def current(self):
        account = self.accounts.get(self.data["active"])
        if not account:
            raise PlanError(MESSAGES["offline"])
        return account


@asynccontextmanager
async def locked(create=False):
    # A refresh token rotates on use. Re-read inside the cross-process lock
    # and keep it until the replacement is durably published.
    files = volume(create)
    with ExitStack() as stack:
        async with asyncio.timeout(30):
            while True:
                try:
                    stack.enter_context(files.locked())
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
        yield Vault(files, create)


def status(account):
    if not account.get("tokens") or time.time() >= account["renew_until"]:
        return "offline"
    if "chatgpt.tokens.use.direct" not in account["tokens"]["scope"].split():
        return "limited"
    return account["status"]


def summary():
    try:
        files = volume()
        if not files.root.exists():
            return {"available": True, "accounts": []}
        vault = Vault(files)
        return dict(
            available=True,
            active=vault.data["active"],
            revision=vault.data["revision"],
            accounts=[
                dict(id=ref, label=a["label"], status=status(a), grants=a["grants"], welcome=a["welcome"])
                for ref, a in vault.accounts.items()
            ],
            models=vault.current()["models"] if vault.data["active"] else [],
        )
    except Exception:
        return {"available": False, "accounts": []}


async def metadata(client):
    response = await client.get(ISSUER + "/.well-known/openid-configuration")
    response.raise_for_status()
    doc = response.json()
    if doc["issuer"] != ISSUER:
        raise ValueError()
    return doc


async def verify(token, issued, nonce):
    import jwt

    async with public_service_client(ISSUER, 262144, 10) as client:
        doc = await metadata(client)
        response = await client.get(doc["jwks_uri"])
        response.raise_for_status()
        kid = jwt.get_unverified_header(token)["kid"]
        key = jwt.PyJWKSet.from_dict(response.json())[kid]
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=issued,
            issuer=ISSUER,
            leeway=5,
            options={"require": ["exp", "sub", "nonce", "aud"]},
        )
    # OpenAI sends the audience as a list. One that also names others must have been issued to this client.
    if claims.get("azp", issued if claims["aud"] in (issued, [issued]) else None) != issued:
        raise jwt.InvalidAudienceError()
    if not claims["sub"] or not secrets.compare_digest(claims["nonce"], nonce):
        raise ValueError()
    return claims


def replace_tokens(account, record):
    old = account.get("tokens", {})
    # Keep only the ID token verified at import. Refresh does not change identity.
    tokens = {"scope": record.get("scope", old.get("scope")), "id_token": old.get("id_token") or record["id_token"]}
    for name in ("access_token", "refresh_token"):
        tokens[name] = record[name]
    if (
        not all(isinstance(v, str) and v.strip() for v in tokens.values())
        or record.get("token_type", "Bearer").lower() != "bearer"
    ):
        raise ValueError()
    # The old refresh token is already used up: never drop the new one over its lifetime. OpenAI's is one hour.
    seconds = record.get("expires_in")
    seconds = min(seconds, 3600) if type(seconds) is int and seconds > 0 else 3600
    now = time.time()
    account.update(tokens=tokens, expires=now + seconds, renew_until=now + 30 * 86400)


async def command(data):
    prepare = data["action"] == "prepare"
    async with locked(create=prepare) as vault:
        now = time.time()
        pending = vault.data["pending"]
        if prepare:
            ref = data.get("account")
            account = vault.accounts[ref] if ref else {}
            if not re.fullmatch("[a-zA-Z0-9_-]{43}", data["nonce"]):
                raise ValueError()
            ticket = secrets.token_urlsafe()
            vault.data["pending"] = {k: v for k, v in pending.items() if v["until"] > now and v["ref"] != ref}
            vault.data["pending"][ticket] = dict(ref=ref, nonce=data["nonce"], until=now + 420)
            vault.save()
            return dict(
                host=vault.data["host"],
                client=account.get("client"),
                ticket=ticket,
                consent=status(account) == "limited",
            )
        if data["action"] != "import":
            raise ValueError()
        attempt = pending.pop(data["ticket"])
        vault.save()
        issued, record, ref = data["client"], data["record"], attempt["ref"]
        if attempt["until"] <= now or not issued or issued == "dynamic_agent_client":
            raise ValueError()
        account = vault.accounts[ref] if ref else {}
        if account and issued != account["client"]:
            raise ValueError()
        if not ref and any(a["client"] == issued for a in vault.accounts.values()):
            raise ValueError()
        identity = await verify(record["id_token"], issued, attempt["nonce"])
        if account and identity["sub"] != account["subject"]:
            raise ValueError()
        ref = ref or secrets.token_hex(8)
        email = identity.get("email") or "ChatGPT"
        account.update(
            client=issued,
            subject=identity["sub"],
            label=f"{email} · {ref[:6]}",
            status="ready",
            models=[],
            grants=[],
            welcome=False,
            generation=secrets.token_hex(12),
        )
        account.pop("tokens", None)
        replace_tokens(account, record)
        enabled = status(account) == "ready"
        account["welcome"] = enabled and not account.get("welcomed")
        vault.accounts[ref] = account
        vault.data["active"] = vault.data["active"] or ref
        vault.save()
        return {"enabled": enabled}


def failure(body):
    if not isinstance(body, dict):
        return ""
    error = body.get("error", body)
    if isinstance(error, str):
        return error
    return error.get("code", "") if isinstance(error, dict) else ""


def invalidate(vault, account):
    account.pop("tokens", None)
    account.update(status="offline", grants=[], models=[], welcome=False)
    vault.save()


async def refresh(vault, account):
    if time.time() < account["expires"] - 60:
        return
    async with public_service_client(ISSUER, 131072, 12) as client:
        response = await client.post(
            AUTH + "/oauth/token",
            data=dict(
                grant_type="refresh_token",
                client_id=account["client"],
                refresh_token=account["tokens"]["refresh_token"],
                resource=RESOURCE,
            ),
        )
        data = response.json()
    if response.status_code == 400 or response.status_code == 401:
        if failure(data) in EXPIRED:
            invalidate(vault, account)
            raise PlanError(MESSAGES["offline"])
    response.raise_for_status()
    replace_tokens(account, data)
    vault.save()


async def revoke(account):
    for delay in (0, 0.5):
        await asyncio.sleep(delay)
        try:
            async with public_service_client(ISSUER, 131072, 8) as client:
                doc = await metadata(client)
                response = await client.post(
                    doc["revocation_endpoint"],
                    data=dict(
                        token=account["tokens"]["refresh_token"],
                        token_type_hint="refresh_token",
                        client_id=account["client"],
                    ),
                )
                if response.status_code < 500:
                    return response.status_code == 200
        except Exception:
            continue
    return False


def check(account, group, slug=None):
    state = status(account)
    if state != "ready":
        raise PlanError(MESSAGES[state])
    if group != "chat" and (group not in GROUPS or group not in account["grants"]):
        raise PlanError("This work does not have permission to use ChatGPT. Check Models.")
    if slug and not any(m["slug"] == slug for m in account["models"]):
        raise PlanError("Choose a model available to the selected ChatGPT account.")


def reject(vault, account, code, http_status=None):
    if code == "token_expired":
        account["expires"] = 0
        vault.save()
        raise PlanError("ChatGPT access expired. Try again to renew it.")
    if code in EXPIRED:
        invalidate(vault, account)
        raise PlanError(MESSAGES["offline"])
    if code == "subscription_sharing_usage_limit_exceeded" or http_status == 429:
        state = "paused"
    elif code == "subscription_sharing_user_not_eligible":
        state = "ineligible"
    elif code in ("chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context"):
        state = "limited"
    elif http_status == 403:
        raise PlanError("Access to ChatGPT is restricted by account, workspace or regional policy.")
    elif http_status == 401 or code == "subscription_sharing_invalid_user":
        raise PlanError("ChatGPT could not verify this session. Check your sign-in in Models.")
    elif http_status == 400 or code == "subscription_sharing_unsupported_capability":
        raise PlanError("ChatGPT did not accept this request. Check the model and tools.")
    else:
        raise PlanError(UNAVAILABLE)
    account["status"] = state
    vault.save()
    raise PlanError(MESSAGES[state])


async def rejected(ref, generation, code, http_status=None):
    async with locked() as vault:
        account = vault.accounts[ref]
        if account.get("generation") == generation and account.get("tokens"):
            reject(vault, account, code, http_status)
    raise PlanError(UNAVAILABLE)


async def catalog(vault, account):
    check(account, "chat")
    await refresh(vault, account)
    check(account, "chat")
    token = account["tokens"]["access_token"]
    async with public_service_client(RESOURCE, 8 * 1048576, 12) as client:
        response = await client.get(RESOURCE + "/models", headers={"Authorization": "Bearer " + token})
        if response.status_code != 200:
            reject(vault, account, response_code(response), response.status_code)
        models = response.json()["models"]
    account["models"] = [
        {"slug": m["slug"], "name": m.get("display_name") or m["slug"]}
        for m in models
        if m.get("visibility") == "list" and re.fullmatch("[a-zA-Z0-9._+-]{1,91}", m.get("slug", ""))
    ]


def response_code(response):
    try:
        return failure(response.json())
    except ValueError:
        return ""


async def manage(data):
    warning = ""
    async with locked() as vault:
        if data["revision"] != vault.data["revision"]:
            raise PlanError("The ChatGPT account changed. Reload Models.")
        ref = data["account"]
        account = vault.accounts[ref]
        action = data["action"]
        if action in ("disconnect", "remove"):
            try:
                if account.get("tokens") and not await revoke(account):
                    warning = "Remote revocation was not confirmed. Disconnect the app in ChatGPT settings."
            finally:
                vault.data["pending"] = {k: v for k, v in vault.data["pending"].items() if v["ref"] != ref}
                if action == "remove":
                    del vault.accounts[ref]
                    if ref == vault.data["active"]:
                        # Never start charging another signed-in account without a selection.
                        vault.data["active"] = None
                    vault.save()
                else:
                    invalidate(vault, account)
            return warning
        if action == "select":
            vault.data["active"] = ref
            account["models"] = []
            vault.save()
            if status(account) == "ready":
                await catalog(vault, account)
        elif ref != vault.data["active"]:
            raise ValueError()
        elif action == "models":
            await catalog(vault, account)
        elif action == "resume" and status(account) == "paused":
            account["status"] = "ready"
            if not account["models"]:
                await catalog(vault, account)
        elif action == "welcome":
            account.update(welcome=False, welcomed=True)
        elif action == "consent" and data["group"] in GROUPS and type(data["allow"]) is bool:
            grants = set(account["grants"])
            if data["allow"]:
                check(account, "chat")
                grants.add(data["group"])
            else:
                grants.discard(data["group"])
            account["grants"] = sorted(grants)
        else:
            raise ValueError()
        vault.save()
    return warning


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(command(json.loads(sys.stdin.buffer.read(262144))))))
    except (Exception, KeyboardInterrupt) as exc:
        # Only the kind of error: its text could repeat a part of the answer.
        sys.exit(f"ChatGPT sign-in did not finish ({type(exc).__name__}). Start again from Models.")
