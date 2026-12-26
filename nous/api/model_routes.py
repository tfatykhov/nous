"""Models are private owner settings. A write never echoes the submitted body."""

import json

from pydantic import ValidationError
from starlette.responses import JSONResponse

from nous.llm.directory import Conflict
from nous.llm.jobs import Profile


def model_routes(settings, guard):
    async def models(request):
        d = settings._model_providers
        if d is None:
            return JSONResponse({"error": "Model settings unavailable."}, status_code=503)
        try:
            if request.method == "PUT":
                body = bytearray()
                async for block in request.stream():
                    if len(body) + len(block) > 256 * 1024:
                        return JSONResponse({"error": "Too many settings."}, status_code=413)
                    body.extend(block)
                data = json.loads(body)
                if not isinstance(data, dict) or type(data.get("revision")) is not int:
                    raise ValueError()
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
            if request.method == "POST":
                result = {"models": await d.discover(request.path_params["name"])}
            else:
                result = await d.summary()
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except Conflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValidationError as exc:
            if any(e["loc"][-1:] == ("address",) for e in exc.errors(include_input=False)):
                return JSONResponse(
                    {"error": "Use https, or the private IP address of a server at home."}, status_code=400
                )
            return JSONResponse({"error": "Check server names, models, limits and prices."}, status_code=400)
        except (ValueError, TypeError, RecursionError):
            return JSONResponse({"error": "Check server names, addresses, models, limits and prices."}, status_code=400)
        except Exception:
            return JSONResponse(
                {"error": "Could not reach the service. Check its address and access."}, status_code=503
            )

    return [
        guard.route("/settings/models", models, methods=["GET", "PUT"]),
        guard.route("/settings/models/{name}/discover", models, methods=["POST"]),
    ]
