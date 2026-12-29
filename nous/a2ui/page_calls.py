"""Companion reads. A page never supplies a source or a script."""

import asyncio
import logging
import time
from datetime import UTC, datetime

from .page_data import covered, encoded, query_data
from .page_publish import check_refresh, check_text, resolve_data
from .pages import PageError

log = logging.getLogger(__name__)


async def current(service, original):
    async with service._db.session() as session:
        row = await service._get_own(session, original.surface_id)
        if (
            not service._settings.a2ui_page_cards_enabled
            or row is None
            or row.status != "live"
            or row.nonce != original.nonce
        ):
            raise PageError("The page changed. Open the current version.")
        return row


async def query(service, surface, args):
    started = time.monotonic()
    code = 422
    name = None
    try:
        if not isinstance(args, dict) or args.keys() != {"query", "inputs"}:
            raise PageError("Invalid query.")
        spec = surface.app_spec or {}
        item = next((q for q in spec.get("queries", []) if q["id"] == args["query"]), None)
        if not item or not covered(spec, [item], "id"):
            raise PageError("Query unavailable.")
        name = item["id"]
        code = 500
        async with asyncio.timeout(20):
            result = await query_data(service, item, args["inputs"])
            await check_text(service, "", [], {"model": {"result": result}})
            await current(service, surface)
        code = 200
        return {"data": result}
    except PageError:
        code = 422
        raise
    except Exception:
        # No exception details from sources, scripts or input parsing cross this boundary.
        raise RuntimeError("Query failed") from None
    finally:
        log.info(
            "page query=%s card=%s duration=%.3f status=%d", name, surface.surface_id, time.monotonic() - started, code
        )


async def refresh(service, original, auto):
    sid = original.surface_id
    # Serialize reads separately so the owner can close or replace the page during a slow read.
    async with service.surface_lock("refresh:" + sid):
        surface = await current(service, original)
        spec = surface.app_spec or {}
        sources = spec.get("data_sources", [])
        interval = surface.components[0].get("refreshSeconds", 0)
        if not sources or (auto and not interval) or not covered(spec, sources, "key"):
            raise PageError("Live updates unavailable.")
        last = service.page_checks.get(sid)
        if auto and last and last[0] == surface.nonce and time.monotonic() - last[1] < interval * 0.8:
            return last[2]
        patches = await resolve_data(service, sources)
        model = surface.data_model
        changed = sorted(
            k for k in patches if k != "meta" and (k not in model or encoded(model[k]) != encoded(patches[k]))
        )
        if changed or not auto:
            await check_refresh(service, surface, patches)
        async with service.surface_lock(sid):
            await current(service, surface)
            seq = 0
            if changed or not auto:
                seq = await service.update_data(sid, None, model | patches)
            result = {"refreshed": changed, "seq": seq, "checkedAt": datetime.now(UTC).isoformat()}
            service.page_checks[sid] = surface.nonce, time.monotonic(), result
            return result if auto else dict(result, refreshed=sorted(patches))
