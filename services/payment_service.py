from dataclasses import dataclass
import uuid

import aiohttp

from config.config import PaymentSettings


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
    "pack_5": TariffPack(
        code="pack_5",
        title="5 сказок",
        tales_count=5,
        amount_rub=349,
        badge="349 ₽ (−30%)",
    ),
    "pack_10": TariffPack(
        code="pack_10",
        title="10 сказок",
        tales_count=10,
        amount_rub=590,
        badge="590 ₽ (−40%)",
    ),
}


class PaymentService:
    YOOKASSA_API = "https://api.yookassa.ru/v3/payments"

    def __init__(self, settings: PaymentSettings):
        self.settings = settings

    @property
    def is_stub(self) -> bool:
        return self.settings.mode == "stub"

    def build_yookassa_payload(
        self,
        pack: TariffPack,
        max_user_id: int,
        local_payment_id: int,
        customer_email: str,
    ) -> dict:
        description = f"Пакет «{pack.title}» (персональные сказки)"
        amount_str = f"{pack.amount_rub}.00"

        receipt: dict = {
            "customer": {"email": customer_email.strip()},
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

        return {
            "amount": {"value": amount_str, "currency": "RUB"},
            "capture": True,
            "confirmation": {
                "type": "redirect",
                "return_url": self.settings.return_url,
            },
            "description": description[:128],
            "receipt": receipt,
            "metadata": {
                "max_user_id": str(max_user_id),
                "local_payment_id": str(local_payment_id),
                "pack_code": pack.code,
            },
        }

    async def create_yookassa_payment(
        self,
        pack: TariffPack,
        max_user_id: int,
        local_payment_id: int,
        customer_email: str,
    ) -> tuple[str, str]:
        """Создаёт платёж в ЮKassa REST API v3 с фискальным чеком (54-ФЗ)."""
        if not self.settings.shop_id or not self.settings.secret_key:
            raise RuntimeError("YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY не заполнены в .env")

        payload = self.build_yookassa_payload(
            pack=pack,
            max_user_id=max_user_id,
            local_payment_id=local_payment_id,
            customer_email=customer_email,
        )
        headers = {"Idempotence-Key": str(uuid.uuid4())}
        auth = aiohttp.BasicAuth(self.settings.shop_id, self.settings.secret_key)

        async with aiohttp.ClientSession(auth=auth) as session:
            async with session.post(self.YOOKASSA_API, json=payload, headers=headers, timeout=20) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"YooKassa error {resp.status}: {data}")
                return data["id"], data["confirmation"]["confirmation_url"]

    async def get_yookassa_status(self, external_id: str) -> str:
        """Возвращает статус платежа в ЮKassa: pending | waiting_for_capture | succeeded | canceled."""
        auth = aiohttp.BasicAuth(self.settings.shop_id, self.settings.secret_key)
        url = f"{self.YOOKASSA_API}/{external_id}"
        async with aiohttp.ClientSession(auth=auth) as session:
            async with session.get(url, timeout=15) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"YooKassa status error {resp.status}: {data}")
                return str(data.get("status", "pending"))
