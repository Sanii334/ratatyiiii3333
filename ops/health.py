"""Expose an opt-in, non-sensitive readiness endpoint for external monitoring."""

import asyncio
import logging
import time
from pathlib import Path

from aiohttp import web


async def serve_health(bot, check_panel, database: Path, port: int):
    last_ready = 0.0

    async def health(_request):
        healthy = last_ready > 0 and time.monotonic() - last_ready <= 300
        return web.Response(status=200 if healthy else 503, headers={"Cache-Control": "no-store"})

    app = web.Application()
    app.router.add_get("/healthz", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        # The hosting platform connects through the container network.
        await web.TCPSite(runner, "0.0.0.0", port).start()  # nosec B104
        while True:
            try:
                await asyncio.wait_for(bot.get_me(), timeout=15)
                if not await check_panel():
                    raise RuntimeError("VPN panel has no inbounds")
                recent = max((entry.stat().st_mtime for entry in (database.parent / "backups").glob("*.db")), default=0)
                if time.time() - recent > 26 * 3600:
                    raise RuntimeError("SQLite backup is stale")
                last_ready = time.monotonic()
            except Exception as exc:
                last_ready = 0.0
                logging.getLogger(__name__).warning("Readiness check failed: %s", type(exc).__name__)
            await asyncio.sleep(120)
    finally:
        await runner.cleanup()
