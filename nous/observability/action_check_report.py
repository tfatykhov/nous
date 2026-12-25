"""Print an agent's action check totals, with and without runs of scripts, and the IDs to review."""

import argparse
import asyncio

from sqlalchemy import text

from nous.config import Settings
from nous.storage.database import Database


async def report(db, agent_id: str, days: int) -> None:
    async with db.session() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = await session.execute(
            text("""
                SELECT c.kind, c.verdict, c.reason, c.work_kind, count(*),
                       -- reason 'script': a command that starts a script file
                       count(*) FILTER (WHERE c.reason <> 'script' AND t.tool_name IS DISTINCT FROM 'run_python'),
                       count(*) FILTER (WHERE c.kind = 'deletion' AND c.reason <> 'script' AND t.id IS NULL),
                       string_agg(concat(c.id, '/', coalesce(c.tool_call_id::text, '-')), ', ' ORDER BY c.id)
                           FILTER (WHERE c.verdict IN ('stop', 'cannot_tell'))
                FROM nous_system.action_checks c
                LEFT JOIN nous_system.tool_call_log t ON t.id = c.tool_call_id AND t.agent_id = c.agent_id
                WHERE c.agent_id = :agent AND c.checked_at >= now() - :days * interval '1 day'
                GROUP BY 1,2,3,4 ORDER BY 1,2,3,4
            """),
            {"agent": agent_id, "days": days},
        )
        unknown = 0
        print("Kind  Verdict  Reason  Work  Count  Without scripts  Note ID/Tool call ID")
        for *shown, no_tool, ids in rows:
            unknown += no_tool
            print(*shown, ids or "", sep="  ")
        print(f"Deletions whose tool is not recorded, so a script among them is in both counts: {unknown}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14)
    days = parser.parse_args().days
    if days < 1:
        parser.error("--days must be positive")
    settings = Settings()
    async with Database(settings) as db:
        await report(db, settings.agent_id, days)


if __name__ == "__main__":
    asyncio.run(main())
