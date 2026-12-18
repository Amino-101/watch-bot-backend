"""Standalone run worker: `python -m app.worker`.

Start one or more of these (with RUN_WORKER_IN_API=false on the API) to run analyses outside the
API process. Stops cleanly on Ctrl+C / SIGTERM; a run interrupted mid-way is marked failed once
its lease expires.
"""

import asyncio
import contextlib
import signal

from app.core.config import get_settings
from app.core.database import get_sessionmaker
from app.core.logging import configure_logging
from app.services.worker import worker_loop


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_format, settings.log_level)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # Windows: Ctrl+C still raises KeyboardInterrupt
            loop.add_signal_handler(sig, stop.set)
    await worker_loop(get_sessionmaker(), stop)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
