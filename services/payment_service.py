import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
import re
from typing import Any
import uuid

import aiohttp

from config.config import PaymentSettings, is_safe_public_url

logger = logging.getLogger(__name__)

EXTERNAL_PAYMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
STRICT_AMOUNT_VALUE_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def is_valid_external_payment_id(external_id: str | None) -> bool:
    return isinstance(external_id, str) and bool(EXTERNAL_PAYMENT_ID_RE.fullmatch(external_id))


def verify_yookassa_payment_succeeded(
    payment_data: dict[str, Any],
    expected_amount_rub: int,
    expected_payment_id: int | None = None,
    expected_user_id: int | None = None,
    expected_pack_code: str | None = None,
) -> tuple[bool, str]:
    """
    Strictly verifies YooKassa payment object before crediting:
    - status == "succeeded" and paid is True
    - amount.currency == "RUB"
    - amount.value is a strict decimal string matching expected_amount_rub
    - metadata dict matches expected local_payment_id, max_user_id, and pack_code
    """
    if not isinstance(payment_data, dict):
        return False, "non-dict payment payload"

    status = str(payment_data.get("status", ""))
    if status != "succeeded":
        return False, f"status={status!r}"

    if payment_data.get("paid") is not True:
        return False, f"paid={payment_data.get('paid')!r}"

    amount = payment_data.get("amount")
    if not isinstance(amount, dict):
        return False, "missing amount object"

    currency = str(amount.get("currency", "")).upper()
    if currency != "RUB":
        return False, f"currency={currency!r}"

    raw_val = amount.get("value")
    if not isinstance(raw_val, str) or not STRICT_AMOUNT_VALUE_RE.fullmatch(raw_val):
        return False, f"invalid amount format={raw_val!r}"

    try:
        actual_amount = Decimal(raw_val)
        expected_amount = Decimal(int(expected_amount_rub))
    except (InvalidOperation, ValueError, TypeError):
        return False, f"invalid amount value={raw_val!r}"

    if not actual_amount.is_finite() or actual_amount <= 0 or actual_amount != expected_amount:
        return False, f"amount mismatch: actual={actual_amount}, expected={expected_amount}"

    expects_meta = any(x is not None for x in (expected_payment_id, expected_user_id, expected_pack_code))
    metadata = payment_data.get("metadata")
    if expects_meta:
        if not isinstance(metadata, dict):
            return False, "missing metadata object"
        if expected_payment_id is not None:
            meta_pid = metadata.get("local_payment_id")
            if meta_pid is None or str(meta_pid) != str(expected_payment_id):
                return False, f"metadata local_payment_id mismatch: {meta_pid!r} != {expected_payment_id}"
        if expected_user_id is not None:
            meta_uid = metadata.get("max_user_id")
            if meta_uid is None or str(meta_uid) != str(expected_user_id):
                return False, f"metadata max_user_id mismatch: {meta_uid!r} != {expected_user_id}"
        if expected_pack_code is not None:
            meta_pack = metadata.get("pack_code")
            if meta_pack is None or str(meta_pack) != str(expected_pack_code):
                return False, f"metadata pack_code mismatch: {meta_pack!r} != {expected_pack_code!r}"

    return True, "ok"


@dataclass(frozen=True)
class TariffPack:
    code: str
    title: str
    tales_count: int
    amount_rub: int
    badge: str


TARIFF_PACKS: dict[str, TariffPack] = {
    "pack_1": TariffPack(
        code="pack_1",
        title="1 сказка",
        tales_count=1,
        amount_rub=99,
        badge="99 ₽",
    ),
    "pack_3": TariffPack(
        code="pack_3",
        title="3 сказки",
        tales_count=3,
        amount_rub=199,
        badge="199 ₽ (−33%)",
    ),
    "pack_5": TariffPack(
        code="pack_5",
        title="5 сказок",
        tales_count=5,
        amount_rub=299,
        badge="299 ₽ (−40%)",
    ),
    "pack_10": TariffPack(
        code="pack_10",
        title="10 сказок",
        tales_count=10,
        amount_rub=490,
        badge="490 ₽ (−50%)",
    ),
}


def get_min_pack_price_rub() -> int:
    return min(p.amount_rub for p in TARIFF_PACKS.values())


class PaymentService:
    YOOKASSA_API = "https://api.yookassa.ru/v3/payments"
    MAX_RETRIES = 3

    def __init__(self, settings: PaymentSettings):
        self.settings = settings

    @property
    def is_stub(self) -> bool:
        return self.settings.mode == "stub"

    @property
    def requires_receipt_email(self) -> bool:
        return not self.is_stub and self.settings.send_receipt

    def build_yookassa_payload(
        self,
        pack: TariffPack,
        max_user_id: int,
        local_payment_id: int,
        customer_email: str | None = None,
    ) -> dict:
        description = f"Пакет «{pack.title}» (персональные сказки)"
        amount_str = f"{pack.amount_rub}.00"

        payload: dict[str, Any] = {
            "amount": {"value": amount_str, "currency": "RUB"},
            "capture": True,
            "confirmation": {
                "type": "redirect",
                "return_url": self.settings.return_url,
            },
            "description": description[:128],
            "metadata": {
                "max_user_id": str(max_user_id),
                "local_payment_id": str(local_payment_id),
                "pack_code": pack.code,
            },
        }

        if self.settings.send_receipt:
            email_clean = (customer_email or "").strip()
            if not email_clean:
                raise ValueError("Customer email is required when YOOKASSA_SEND_RECEIPT is enabled")
            receipt: dict[str, Any] = {
                "customer": {"email": email_clean},
                "items": [
                    {
                        "description": description[:128],
                        "quantity": 1,
                        "amount": {"value": amount_str, "currency": "RUB"},
                        "vat_code": self.settings.vat_code,
                        "payment_mode": "full_payment",
                        "payment_subject": "service",
                        "measure": "piece",
                    }
                ],
            }
            if self.settings.tax_system_code is not None:
                receipt["tax_system_code"] = self.settings.tax_system_code
            payload["receipt"] = receipt

        return payload

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        json_payload: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout_sec: int = 20,
    ) -> dict[str, Any]:
        if not self.settings.shop_id or not self.settings.secret_key:
            raise RuntimeError("YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY не заполнены в .env")

        auth = aiohttp.BasicAuth(self.settings.shop_id, self.settings.secret_key)
        timeout = aiohttp.ClientTimeout(total=timeout_sec)

        last_exc: Exception | None = None
        async with aiohttp.ClientSession(auth=auth, timeout=timeout) as session:
            for attempt in range(self.MAX_RETRIES):
                try:
                    req_kwargs: dict[str, Any] = {}
                    if json_payload is not None:
                        req_kwargs["json"] = json_payload
                    if headers is not None:
                        req_kwargs["headers"] = headers

                    req_ctx = session.post(url, **req_kwargs) if method == "POST" else session.get(url, **req_kwargs)
                    async with req_ctx as resp:
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {"raw": "non-json response"}

                        if resp.status in RETRYABLE_STATUS_CODES and attempt + 1 < self.MAX_RETRIES:
                            retry_after = None
                            if hasattr(resp, "headers") and resp.headers:
                                retry_after = resp.headers.get("Retry-After")
                            try:
                                delay = min(5.0, float(retry_after)) if retry_after else (0.5 * (2 ** attempt))
                            except ValueError:
                                delay = 0.5 * (2 ** attempt)
                            logger.warning(
                                "YooKassa %s %s returned %s, retrying in %.2fs (attempt %s/%s)",
                                method,
                                url,
                                resp.status,
                                delay,
                                attempt + 1,
                                self.MAX_RETRIES,
                            )
                            await asyncio.sleep(delay)
                            continue

                        if resp.status >= 400:
                            raise RuntimeError(f"YooKassa error {resp.status}: {data}")
                        if not isinstance(data, dict):
                            raise RuntimeError(f"YooKassa returned non-dict response: {type(data).__name__}")
                        return data
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_exc = exc
                    if attempt + 1 < self.MAX_RETRIES:
                        await asyncio.sleep(0.5 * (2 ** attempt))
                        continue
                    raise

        if last_exc:
            raise last_exc
        raise RuntimeError("YooKassa request exhausted retries")

    async def create_yookassa_payment(
        self,
        pack: TariffPack,
        max_user_id: int,
        local_payment_id: int,
        customer_email: str | None = None,
    ) -> tuple[str, str]:
        payload = self.build_yookassa_payload(
            pack=pack,
            max_user_id=max_user_id,
            local_payment_id=local_payment_id,
            customer_email=customer_email,
        )
        headers = {"Idempotence-Key": str(uuid.uuid4())}
        data = await self._request_json(
            "POST",
            self.YOOKASSA_API,
            json_payload=payload,
            headers=headers,
            timeout_sec=20,
        )
        ext_id = str(data.get("id", ""))
        if not is_valid_external_payment_id(ext_id):
            raise RuntimeError(f"YooKassa returned invalid payment id: {ext_id!r}")

        confirmation = data.get("confirmation")
        pay_url = str(confirmation.get("confirmation_url", "")) if isinstance(confirmation, dict) else ""
        if not is_safe_public_url(pay_url, require_https=True):
            raise RuntimeError(f"YooKassa returned unsafe or non-HTTPS confirmation_url: {pay_url!r}")

        return ext_id, pay_url

    async def get_yookassa_payment(self, external_id: str) -> dict[str, Any]:
        if not is_valid_external_payment_id(external_id):
            raise ValueError(f"Invalid YooKassa external_id format: {external_id!r}")
        url = f"{self.YOOKASSA_API}/{external_id}"
        return await self._request_json("GET", url, timeout_sec=15)

    async def get_yookassa_status(self, external_id: str) -> str:
        data = await self.get_yookassa_payment(external_id)
        return str(data.get("status", "pending"))
