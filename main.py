import asyncio
import os
import sys

from app.bot import run_bot

if __name__ == "__main__":
    if sys.platform.startswith("win") or os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run_bot())
