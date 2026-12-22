from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI

from config.config import Config
from services.payment_service import PaymentService


@dataclass
class AppRuntime:
    config: Config
    bot: Any
    ai_client: AsyncOpenAI
    payment_service: PaymentService


_runtime: AppRuntime | None = None


def set_runtime(runtime: AppRuntime) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> AppRuntime:
    if _runtime is None:
        raise RuntimeError("AppRuntime is not initialized")
    return _runtime
