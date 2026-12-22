from dataclasses import dataclass
from pathlib import Path
from environs import Env

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_default_data_dir() -> Path:
    bothost_data = Path("/app/data")
    if bothost_data.is_dir():
        return bothost_data
    return PROJECT_ROOT / "data"


@dataclass
class BotSettings:
    token: str
    bot_link: str
    free_tales_on_start: int


@dataclass
class LogSettings:
    level: str
    format: str


@dataclass
class StorageSettings:
    data_dir: Path
    db_path: str
    extra_assets_dirs: tuple[Path, ...]


@dataclass
class AISettings:
    api_key: str
    base_url: str
    model: str


@dataclass
class PaymentSettings:
    mode: str  # "stub" | "yookassa"
    shop_id: str
    secret_key: str
    return_url: str
    vat_code: int
    tax_system_code: int | None
    fallback_receipt_email: str


@dataclass
class Config:
    bot: BotSettings
    log: LogSettings
    db: StorageSettings
    ai: AISettings
    payment: PaymentSettings


def load_config(path: str | None = None) -> Config:
    env = Env()
    env.read_env(path)

    token = env.str("MAX_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("MAX_BOT_TOKEN must not be empty in .env")

    ai_key = env.str("DEEPSEEK_API_KEY", "").strip()
    if not ai_key:
        raise ValueError("DEEPSEEK_API_KEY must not be empty in .env")

    payment_mode = env.str("PAYMENT_MODE", "stub").strip().lower()
    if payment_mode not in {"stub", "yookassa"}:
        raise ValueError("PAYMENT_MODE must be either 'stub' or 'yookassa'")

    raw_data_dir = env.str("DATA_DIR", "").strip()
    data_dir = Path(raw_data_dir) if raw_data_dir else _resolve_default_data_dir()

    raw_db_path = env.str("SQLITE_DB_PATH", "").strip()
    db_path = raw_db_path if raw_db_path else str(data_dir / "skazki.db")
    extra_assets_dirs = (data_dir / "assets", data_dir)

    raw_tax = env.str("YOOKASSA_TAX_SYSTEM_CODE", "").strip()
    tax_system_code = int(raw_tax) if raw_tax else None

    return Config(
        bot=BotSettings(
            token=token,
            bot_link=env.str("BOT_LINK", "max.ru").strip(),
            free_tales_on_start=env.int("FREE_TALES_ON_START", 2),
        ),
        log=LogSettings(
            level=env.str("LOG_LEVEL", "INFO").upper(),
            format=env.str(
                "LOG_FORMAT",
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            ),
        ),
        db=StorageSettings(
            data_dir=data_dir,
            db_path=db_path,
            extra_assets_dirs=extra_assets_dirs,
        ),
        ai=AISettings(
            api_key=ai_key,
            base_url=env.str("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=env.str("DEEPSEEK_MODEL", "deepseek-flash"),
        ),
        payment=PaymentSettings(
            mode=payment_mode,
            shop_id=env.str("YOOKASSA_SHOP_ID", "").strip(),
            secret_key=env.str("YOOKASSA_SECRET_KEY", "").strip(),
            return_url=env.str("YOOKASSA_RETURN_URL", "https://max.ru").strip(),
            vat_code=env.int("YOOKASSA_VAT_CODE", 1),
            tax_system_code=tax_system_code,
            fallback_receipt_email=env.str("YOOKASSA_FALLBACK_EMAIL", "").strip(),
        ),
    )
