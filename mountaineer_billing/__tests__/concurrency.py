import asyncio

from iceaxe import DBConnection


async def wait_for_blocked_writer(holder: DBConnection, writer: DBConnection) -> None:
    """Release the transaction only once Postgres confirms a competing writer."""
    async with asyncio.timeout(10):
        while not await holder.conn.fetchval(
            "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))",
            writer.conn.get_server_pid(),
        ):
            await asyncio.sleep(0)
