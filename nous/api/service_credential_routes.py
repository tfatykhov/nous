"""Owner-only management of host-side services and their write-only API keys."""

import json
from collections.abc import Awaitable, Callable
from functools import partial

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from nous.api.owner_guard import OwnerGuard
from nous.integrations.command_accounts import command_keys_isolated
from nous.integrations.command_keys import KeyProblem
from nous.integrations.service_credentials import (
    ServiceConfig,
    ServiceConflict,
    ServiceCredentialStore,
    ServiceCredentialUnavailable,
)


def build_service_credential_routes(
    *, store: ServiceCredentialStore, guard: OwnerGuard, on_change: Callable[[], Awaitable[None]]
) -> list[Route]:
    async def list_services(request: Request):
        return JSONResponse(
            {
                "services": [item.model_dump(mode="json") for item in await store.list_all()],
                "can_store_keys": store.can_store_keys(),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def read_body(request: Request):
        # Bound even a chunked body before parsing untrusted JSON, including on the write-only key route.
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 64 * 1024:
                return JSONResponse({"error": "request is too large"}, status_code=413)
            data.extend(chunk)
        return data

    async def change(request: Request, *, key_route: bool = False):
        data = await read_body(request)
        if isinstance(data, JSONResponse):
            return data
        name = request.path_params["name"]
        try:
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError("use a JSON object")
            revision = body.pop("expected_revision", None)
            if revision is not None and not isinstance(revision, str):
                raise ValueError("invalid expected revision")
            if key_route or request.method == "DELETE":
                if not revision:
                    raise ValueError("send the reviewed service revision")
                if key_route and request.method == "PUT":
                    if set(body) != {"key"} or not isinstance(body["key"], str):
                        raise ValueError("enter the credential header value")
                    result = await store.set_key(name, body["key"], revision)
                elif body:
                    raise ValueError("unexpected fields")
                elif key_route:
                    result = await store.set_key(name, None, revision)
                else:
                    await store.remove(name, revision)
                    result = None
            else:
                if "name" in body:
                    raise ValueError("the service name is given in the URL")
                config = ServiceConfig(name=name, **body)
                result = await store.save(config, revision)
        except ValidationError as exc:
            problem = exc.errors(include_input=False, include_context=False)[0]
            # The location of an extra field is supplied by the caller. Never send it back.
            field = (
                problem["loc"][0]
                if problem["loc"] and problem["loc"][0] in ServiceConfig.model_fields
                else "definition"
            )
            return JSONResponse({"error": f"{field}: {problem['msg']}"}, status_code=400)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        except ServiceConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ServiceCredentialUnavailable as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        # Never serialize secret database/HTTP exception details in a management response.
        try:
            await on_change()
        except Exception:
            return JSONResponse({"error": "saved; refreshing the available operations failed"}, status_code=503)
        return JSONResponse(
            {"service": result.model_dump(mode="json") if result is not None else None},
            headers={"Cache-Control": "no-store"},
        )

    async def command_keys(request: Request):
        keys = store.commands
        try:
            if request.method not in {"GET", "HEAD"}:
                data = await read_body(request)
                if isinstance(data, JSONResponse):
                    return data
                await keys.change(request.path_params["name"], json.loads(data or b"{}"), request.method)
            return JSONResponse(
                {
                    "keys": await keys.listing(),
                    "available": store.can_store_keys(),
                    "isolated": command_keys_isolated(),
                },
                headers={"Cache-Control": "no-store"},
            )
        except KeyProblem as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            return JSONResponse({"error": "Invalid key details."}, status_code=400)
        except Exception:
            return JSONResponse({"error": "Could not update the key list. Refresh and try again."}, status_code=503)

    base = "/integrations/services"
    return [
        guard.route("/integrations/keys", command_keys, methods=["GET"]),
        guard.route("/integrations/keys/{name}", command_keys, methods=["POST", "PUT", "DELETE"]),
        guard.route(base, list_services, methods=["GET"]),
        guard.route(base + "/{name}", change, methods=["PUT", "DELETE"]),
        guard.route(base + "/{name}/key", partial(change, key_route=True), methods=["PUT", "DELETE"]),
    ]
