from __future__ import annotations

from html.parser import HTMLParser
import re
from typing import Any, Dict, List, Optional, Tuple


ALLOWED_MAX_HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "del", "code", "pre", "a"}


class _HTMLBalanceChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: List[str] = []
        self.errors: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t not in ALLOWED_MAX_HTML_TAGS:
            self.errors.append(f"Неподдерживаемый тег: <{tag}>")
        if t == "a":
            href = dict(attrs).get("href") or ""
            if not href.startswith(("http://", "https://")):
                self.errors.append(f"Некорректный href в <a>: {href!r}")
        self.stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"Нарушен баланс тегов на </{tag}> (стек: {self.stack})")
            return
        self.stack.pop()


def assert_valid_max_html(text: str, *, max_len: int = 4000, context: str = "") -> None:
    """Проверяет валидность HTML, длину текста и отсутствие незакрытых сущностей."""
    if not isinstance(text, str) or not text.strip():
        raise AssertionError(f"[{context}] Пустой текст сообщения")
    if len(text) > max_len:
        raise AssertionError(f"[{context}] Превышен лимит длины: {len(text)} > {max_len}")
    if "<script" in text.lower():
        raise AssertionError(f"[{context}] Обнаружен неэкранированный <script>")
    if re.search(r"&[A-Za-z0-9#]+$", text):
        raise AssertionError(f"[{context}] Обрезанная HTML-сущность в конце текста")

    checker = _HTMLBalanceChecker()
    checker.feed(text)
    checker.close()
    if checker.errors:
        raise AssertionError(f"[{context}] Ошибки HTML: {checker.errors}")
    if checker.stack:
        raise AssertionError(f"[{context}] Незакрытые теги: {checker.stack}")


def extract_button_rows(markup: Any) -> List[List[Dict[str, Any]]]:
    """Нормализует inline-клавиатуру (dict или объект maxapi Attachment) к списку рядов словарей."""
    if isinstance(markup, dict):
        if "buttons" in markup:
            raw_rows = markup["buttons"]
        elif isinstance(markup.get("payload"), dict):
            raw_rows = markup["payload"].get("buttons", [])
        else:
            raw_rows = []
    elif hasattr(markup, "model_dump"):
        dumped = markup.model_dump()
        payload = dumped.get("payload") or {}
        raw_rows = payload.get("buttons", []) if isinstance(payload, dict) else []
    else:
        payload = getattr(markup, "payload", None)
        raw_rows = getattr(payload, "buttons", []) if payload is not None else []

    rows: List[List[Dict[str, Any]]] = []
    for row in raw_rows:
        out_row: List[Dict[str, Any]] = []
        for btn in row:
            if isinstance(btn, dict):
                out_row.append(btn)
            elif hasattr(btn, "model_dump"):
                out_row.append(btn.model_dump())
            else:
                out_row.append({
                    "type": getattr(btn, "type", None),
                    "text": getattr(btn, "text", ""),
                    "payload": getattr(btn, "payload", ""),
                    "url": getattr(btn, "url", ""),
                })
        rows.append(out_row)
    return rows


def assert_valid_buttons(
    rows: List[List[Dict[str, Any]]],
    *,
    allow_empty: bool = False,
    context: str = "",
) -> None:
    """Проверяет структуру inline-клавиатуры MAX (длины подписей, payload, URL)."""
    if not allow_empty and not rows:
        raise AssertionError(f"[{context}] Пустая клавиатура (тупиковый экран)")
    for r_idx, row in enumerate(rows):
        if not (1 <= len(row) <= 5):
            raise AssertionError(f"[{context}] В ряду {r_idx} некорректное число кнопок: {len(row)}")
        for b_idx, btn in enumerate(row):
            btype = str(btn.get("type", "")).lower()
            title = btn.get("text", "")
            if not title or len(title) > 64:
                raise AssertionError(
                    f"[{context}] Кнопка [{r_idx}][{b_idx}] с некорректной длиной текста ({len(title)}): {title!r}"
                )
            if btype.endswith("callback"):
                payload = btn.get("payload", "")
                if not payload or len(payload.encode("utf-8")) > 128:
                    raise AssertionError(f"[{context}] Payload превышает 128 байт: {payload!r}")
            elif btype.endswith("link"):
                url = btn.get("url", "")
                if not url.startswith(("http://", "https://")):
                    raise AssertionError(f"[{context}] Некорректный URL в link-кнопке: {url!r}")
            else:
                raise AssertionError(f"[{context}] Неизвестный тип кнопки: {btype!r}")


class FakeYooKassaClient:
    """Универсальный мок ЮKassa API v3 для тестирования оплат, отмен и подмены сумм."""

    def __init__(self) -> None:
        self.payments: Dict[str, Dict[str, Any]] = {}
        self.created_calls: List[Dict[str, Any]] = []
        self._seq = 0

    async def create_payment(
        self,
        *,
        amount_rub: int,
        description: str,
        metadata: Dict[str, Any],
        idempotence_key: Optional[str] = None,
        receipt_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._seq += 1
        pid = f"2f000000-000f-5000-8000-{self._seq:012d}"
        payment = {
            "id": pid,
            "status": "pending",
            "paid": False,
            "amount": {"value": f"{amount_rub}.00", "currency": "RUB"},
            "description": description,
            "metadata": dict(metadata),
            "confirmation": {"type": "redirect", "confirmation_url": f"https://yookassa.test/pay/{pid}"},
            "receipt_email": receipt_email,
            "idempotence_key": idempotence_key,
        }
        self.payments[pid] = payment
        self.created_calls.append(payment)
        return payment

    async def get_payment(self, payment_id: str) -> Dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", payment_id):
            raise ValueError(f"Invalid payment_id format: {payment_id!r}")
        if payment_id not in self.payments:
            raise KeyError(f"Payment not found: {payment_id}")
        return dict(self.payments[payment_id])

    def mark_succeeded(
        self,
        payment_id: str,
        *,
        override_amount: Optional[str] = None,
        override_currency: Optional[str] = None,
        paid: bool = True,
    ) -> None:
        p = self.payments[payment_id]
        p["status"] = "succeeded"
        p["paid"] = paid
        if override_amount is not None:
            p["amount"] = dict(p["amount"], value=override_amount)
        if override_currency is not None:
            p["amount"] = dict(p["amount"], currency=override_currency)

    def mark_canceled(self, payment_id: str) -> None:
        p = self.payments[payment_id]
        p["status"] = "canceled"
        p["paid"] = False
