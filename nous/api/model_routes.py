"""Models are private owner settings. A write never echoes the submitted body."""

import json
from pathlib import Path

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

from nous.api.owner_guard import OWNER
from nous.brain.search_models import Choice, SearchModel, probe
from nous.llm import plan_session
from nous.llm.directory import Conflict
from nous.llm.jobs import Profile


class PlanAudience:
    """Keep guest and MCP requests out of the plan, including auxiliary
    calls during retrieval and streaming that carry their own job context."""

    def __init__(self, app, guard):
        self.app, self.guard = app, guard

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        chat = path.rstrip("/") in ("/chat", "/chat/stream")
        if scope["type"] != "http" or not (chat or path == "/mcp" or path.startswith("/mcp/")):
            return await self.app(scope, receive, send)
        verified = chat and await self.guard.grants(Request(scope), OWNER)
        token = plan_session.owner_request.set(verified)
        try:
            return await self.app(scope, receive, send)
        finally:
            plan_session.owner_request.reset(token)


def model_routes(settings, guard):
    async def models(request):
        d = settings._model_providers
        if d is None:
            return JSONResponse({"error": "Model settings unavailable."}, status_code=503)
        try:
            search = request.url.path.endswith("/models/search")
            plan = request.url.path.endswith("/models/chatgpt")
            if request.url.path.endswith("/models/chatgpt/helper.py"):
                return FileResponse(
                    Path(__file__).resolve().parents[2] / "scripts/nous_chatgpt.py",
                    filename="nous-chatgpt.py",
                    media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"},
                )
            if request.method == "PUT" or ((search or plan) and request.method == "POST"):
                body = bytearray()
                async for block in request.stream():
                    if len(body) + len(block) > 256 * 1024:
                        return JSONResponse({"error": "Too many settings."}, status_code=413)
                    body.extend(block)
                data = json.loads(body)
                if not isinstance(data, dict) or type(data.get("revision")) is not int:
                    raise ValueError()
                if plan:
                    warning = await plan_session.manage(data)
                    return JSONResponse(
                        {"plan": d.plan(d.profile), "warning": warning}, headers={"Cache-Control": "no-store"}
                    )
                if search:
                    if data["revision"] != d.revision:
                        raise Conflict("Servers changed. Reload the page.")
                    action = data["action"]
                    job = d.search
                    if action == "preview":
                        result = await job.preview(Choice.model_validate(data["choice"]))
                        return JSONResponse(result, headers={"Cache-Control": "no-store"})
                    if action == "start":
                        spec = SearchModel.model_validate(data["spec"])
                        choice = Choice.model_validate(spec.model_dump(include=set(Choice.model_fields)))
                        if spec != await probe(choice, d):
                            raise Conflict("The server changed. Check the model again.")
                        await job.start(spec)
                    elif action == "stop":
                        await job.stop(data["attempt"])
                    elif action == "back":
                        await job.go_back(data["generation"])
                    elif action == "retry":
                        job.resume()
                    elif action == "confirm":
                        await job.confirm(data["generation"], data["limits"])
                    elif action == "remove":
                        await job.remove_previous(data["generation"])
                    else:
                        raise ValueError()
                    return JSONResponse(await job.summary(), headers={"Cache-Control": "no-store"})
                changes = data.get("keys", {})
                if not isinstance(changes, dict) or not all(isinstance(v, str) for v in changes.values()):
                    raise ValueError()
                await d.save(
                    data["revision"],
                    Profile.model_validate(data.get("profile")),
                    changes,
                    retest=data.get("test"),
                    actor=guard.proof(request),
                )
            if search:
                result = await d.search.summary()
            elif request.method == "POST":
                result = {"models": await d.discover(request.path_params["name"])}
            else:
                result = await d.summary()
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except (Conflict, plan_session.PlanError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValidationError as exc:
            if any(e["loc"][-1:] == ("address",) for e in exc.errors(include_input=False)):
                return JSONResponse(
                    {"error": "Use https, or the private IP address of a server at home."}, status_code=400
                )
            return JSONResponse({"error": "Check server names, models, limits and prices."}, status_code=400)
        except (ValueError, KeyError, TypeError, RecursionError):
            return JSONResponse({"error": "Check server names, addresses, models, limits and prices."}, status_code=400)
        except Exception:
            return JSONResponse(
                {"error": "Could not reach the service. Check its address and access."}, status_code=503
            )

    return [
        guard.route("/settings/models", models, methods=["GET", "PUT"]),
        guard.route("/settings/models/search", models, methods=["GET", "POST"]),
        guard.route("/settings/models/chatgpt", models, methods=["POST"]),
        guard.route("/settings/models/chatgpt/helper.py", models, methods=["GET"]),
        guard.route("/settings/models/{name}/discover", models, methods=["POST"]),
    ]
