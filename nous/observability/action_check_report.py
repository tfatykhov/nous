"""Print an agent's action check totals and the IDs to review."""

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
                SELECT kind, verdict, reason, work_kind, count(*),
                       string_agg(concat(id, '/', coalesce(tool_call_id::text, '-')), ', ' ORDER BY id)
                           FILTER (WHERE verdict IN ('stop', 'cannot_tell'))
                FROM nous_system.action_checks
                WHERE agent_id = :agent AND checked_at >= now() - :days * interval '1 day'
                GROUP BY 1,2,3,4 ORDER BY 1,2,3,4
            """),
            {"agent": agent_id, "days": days},
        )
        print("Kind  Verdict  Reason  Work  Count  Note ID/Tool call ID")
        for row in rows:
            print(*row[:-1], row[-1] or "", sep="  ")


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
