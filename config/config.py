from dataclasses import dataclass
import ipaddress
from pathlib import Path
import re
from urllib.parse import urlparse

from environs import Env

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOT_LINK = "https://clck.ru/3XnJyR"
DEFAULT_RETURN_URL = "https://max.ru"

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?$")
_DNS_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9]{2,59})$")
_EMAIL_LOCAL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._%+\-]{0,62}[A-Za-z0-9])?$")
_EMAIL_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?$")
_EMAIL_TLD_RE = re.compile(r"^(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9]{2,59})$", re.IGNORECASE)


def _resolve_default_data_dir() -> Path:
    bothost_data = Path("/app/data")
    if bothost_data.is_dir():
        return bothost_data
    return PROJECT_ROOT / "data"


def _env_int(env: Env, key: str, default: int) -> int:
    raw = env.str(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {key} must be an integer, got {raw!r}") from exc


def is_valid_email(value: str) -> bool:
    """Strict linear O(N) email validator rejecting HTML chars, edge dots/hyphens, and invalid TLDs."""
    s = (value or "").strip()
    if not s or len(s) > 120 or ".." in s or s.count("@") != 1:
        return False
    local, domain = s.split("@", 1)
    if not _EMAIL_LOCAL_RE.fullmatch(local):
        return False
    if "." not in domain or len(domain) > 253:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    if any(not _EMAIL_DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False
    if not _EMAIL_TLD_RE.fullmatch(labels[-1]):
        return False
    return True


def is_safe_public_url(url: str, *, require_https: bool = False) -> bool:
    """
    Validates that URL uses https (or http/https when require_https=False), has no userinfo,
    has a valid port, and points to a public hostname or globally routable IP (blocks localhost,
    .local, .internal, CGNAT, shorthand/octal/hex IPs, private/loopback IPs).
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2048 or any(ch.isspace() for ch in raw):
        return False

    try:
        parsed = urlparse(raw)
    except ValueError:
        return False

    allowed_schemes = {"https"} if require_https else {"http", "https"}
    if parsed.scheme not in allowed_schemes:
        return False

    if parsed.username is not None or parsed.password is not None:
        return False

    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or len(host) > 253:
        return False

    if host in {"localhost", "ip6-localhost", "ip6-loopback"}:
        return False
    if host.endswith((".local", ".internal", ".localhost", ".lan", ".home.arpa")):
        return False

    try:
        ip_obj = ipaddress.ip_address(host)
        return bool(ip_obj.is_global)
    except ValueError:
        pass

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False

    if "." not in ascii_host or len(ascii_host) > 253:
        return False
    labels = ascii_host.split(".")
    if len(labels) < 2:
        return False
    if any(not _DNS_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False
    if not _DNS_TLD_RE.fullmatch(labels[-1]):
        return False

    return True


def normalize_public_url(raw_url: str, fallback: str, *, require_https: bool = False) -> str:
    raw = (raw_url or "").strip()
    if not raw:
        return fallback
    candidate = raw if "://" in raw else f"https://{raw}"
    if is_safe_public_url(candidate, require_https=require_https):
        return candidate
    return fallback


def _parse_int_set(raw: str) -> frozenset[int]:
    result: set[int] = set()
    for part in (raw or "").split(","):
        s = part.strip()
        if not s:
            continue
        try:
            result.add(int(s))
        except ValueError:
            continue
    return frozenset(result)


@dataclass
class BotSettings:
    token: str
    bot_link: str
    bot_username: str
    free_tales_on_start: int
    referral_bonus_tales: int
    referral_invited_bonus: int
    referral_max_rewards: int
    fsm_ttl_seconds: int
    admin_user_ids: frozenset[int]

    @property
    def is_referral_enabled(self) -> bool:
        return self.referral_bonus_tales > 0 and self.referral_max_rewards > 0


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
    timeout_sec: float


@dataclass
class PaymentSettings:
    mode: str  # "stub" | "yookassa"
    shop_id: str
    secret_key: str
    return_url: str
    send_receipt: bool
    vat_code: int
    tax_system_code: int | None
    fallback_receipt_email: str
    poll_interval_sec: int
    poll_window_min: int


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

    shop_id = env.str("YOOKASSA_SHOP_ID", "").strip()
    secret_key = env.str("YOOKASSA_SECRET_KEY", "").strip()
    if payment_mode == "yookassa" and (not shop_id or not secret_key):
        raise ValueError("YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY must be set when PAYMENT_MODE=yookassa")

    fallback_email = env.str("YOOKASSA_FALLBACK_EMAIL", "").strip()
    if fallback_email and not is_valid_email(fallback_email):
        raise ValueError(f"YOOKASSA_FALLBACK_EMAIL is not a valid email address: {fallback_email!r}")

    raw_data_dir = env.str("DATA_DIR", "").strip()
    data_dir = Path(raw_data_dir) if raw_data_dir else _resolve_default_data_dir()

    raw_db_path = env.str("SQLITE_DB_PATH", "").strip()
    db_path = raw_db_path if raw_db_path else str(data_dir / "skazki.db")
    extra_assets_dirs = (data_dir / "assets", data_dir)

    raw_tax = env.str("YOOKASSA_TAX_SYSTEM_CODE", "").strip()
    tax_system_code = _env_int(env, "YOOKASSA_TAX_SYSTEM_CODE", 0) if raw_tax else None

    raw_bot_link = env.str("BOT_LINK", "").strip()
    if not raw_bot_link or raw_bot_link.rstrip("/").lower() in {"max.ru", "https://max.ru", "http://max.ru"}:
        bot_link = DEFAULT_BOT_LINK
    else:
        bot_link = normalize_public_url(raw_bot_link, DEFAULT_BOT_LINK)

    return_url = normalize_public_url(
        env.str("YOOKASSA_RETURN_URL", DEFAULT_RETURN_URL).strip(),
        DEFAULT_RETURN_URL,
        require_https=True,
    )

    send_receipt_raw = env.str("YOOKASSA_SEND_RECEIPT", "true").strip().lower()
    send_receipt = send_receipt_raw not in {"0", "false", "no", "off"}

    return Config(
        bot=BotSettings(
            token=token,
            bot_link=bot_link,
            bot_username=env.str("BOT_USERNAME", "").strip().lstrip("@"),
            free_tales_on_start=max(0, _env_int(env, "FREE_TALES_ON_START", 1)),
            referral_bonus_tales=max(0, _env_int(env, "REFERRAL_BONUS_TALES", 1)),
            referral_invited_bonus=max(0, _env_int(env, "REFERRAL_INVITED_BONUS", 0)),
            referral_max_rewards=max(0, _env_int(env, "REFERRAL_MAX_REWARDS", 3)),
            fsm_ttl_seconds=max(60, _env_int(env, "FSM_TTL_SECONDS", 7200)),
            admin_user_ids=_parse_int_set(env.str("ADMIN_USER_IDS", "")),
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
            base_url=env.str("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip(),
            model=env.str("DEEPSEEK_MODEL", "deepseek-flash").strip(),
            timeout_sec=float(max(10, _env_int(env, "DEEPSEEK_TIMEOUT_SEC", 90))),
        ),
        payment=PaymentSettings(
            mode=payment_mode,
            shop_id=shop_id,
            secret_key=secret_key,
            return_url=return_url,
            send_receipt=send_receipt,
            vat_code=_env_int(env, "YOOKASSA_VAT_CODE", 1),
            tax_system_code=tax_system_code,
            fallback_receipt_email=fallback_email,
            poll_interval_sec=max(5, _env_int(env, "PAYMENT_POLL_INTERVAL_SEC", 20)),
            poll_window_min=max(5, _env_int(env, "PAYMENT_POLL_WINDOW_MIN", 45)),
        ),
    )
