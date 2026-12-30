from dataclasses import dataclass
import re
from typing import Any

from openai import AsyncOpenAI

from config.config import Config, DEFAULT_BOT_LINK, normalize_public_url
from services.payment_service import PaymentService


@dataclass
class AppRuntime:
    config: Config
    bot: Any
    ai_client: AsyncOpenAI
    payment_service: PaymentService
    bot_username: str = ""

    def get_resolved_username(self) -> str:
        if self.bot_username:
            return self.bot_username.lstrip("@")
        if self.config.bot.bot_username:
            return self.config.bot.bot_username.lstrip("@")
        m = re.match(r"^(?:https?://)?max\.ru/([A-Za-z0-9_]+)", self.config.bot.bot_link.strip())
        if m:
            return m.group(1)
        return ""

    def get_direct_bot_url(self) -> str:
        username = self.get_resolved_username()
        if username:
            return f"https://max.ru/{username}"
        return normalize_public_url(self.config.bot.bot_link, DEFAULT_BOT_LINK)

    def is_referral_active(self) -> bool:
        """True only when referral bonuses are enabled AND bot username is resolved for deep-links."""
        return self.config.bot.is_referral_enabled and bool(self.get_resolved_username())

    def get_referral_link(self, user_id: int) -> str:
        """Returns a valid ?start=ref_<user_id> deep-link, or empty string if bot username is unknown."""
        username = self.get_resolved_username()
        if username:
            return f"https://max.ru/{username}?start=ref_{user_id}"
        return ""


_runtime: AppRuntime | None = None


def set_runtime(runtime: AppRuntime) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> AppRuntime:
    if _runtime is None:
        raise RuntimeError("AppRuntime is not initialized")
    return _runtime
