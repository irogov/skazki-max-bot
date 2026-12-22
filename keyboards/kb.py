from maxapi.enums.intent import Intent
from maxapi.types import CallbackButton, LinkButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from services.fairytale_properties import AGE_GROUPS, PROBLEM_TOPICS
from services.payment_service import TARIFF_PACKS


def main_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="✨ Создать сказку", payload="wizard:start", intent=Intent.POSITIVE))
    kb.row(
        CallbackButton(text="📚 Мои сказки", payload="tales:list", intent=Intent.DEFAULT),
        CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
    )
    kb.row(CallbackButton(text="ℹ️ Помощь", payload="menu:help", intent=Intent.DEFAULT))
    return kb.as_markup()


def age_kb():
    kb = InlineKeyboardBuilder()
    for group_id, cfg in AGE_GROUPS.items():
        kb.row(CallbackButton(text=cfg["label"], payload=f"wizard:age:{group_id}", intent=Intent.DEFAULT))
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def gender_kb():
    kb = InlineKeyboardBuilder()
    kb.row(
        CallbackButton(text="👦 Мальчик", payload="wizard:gender:boy", intent=Intent.DEFAULT),
        CallbackButton(text="👧 Девочка", payload="wizard:gender:girl", intent=Intent.DEFAULT),
    )
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def problem_kb():
    kb = InlineKeyboardBuilder()
    for topic_code, cfg in PROBLEM_TOPICS.items():
        intent = Intent.POSITIVE if topic_code == "magic" else Intent.DEFAULT
        kb.row(CallbackButton(text=cfg["button"], payload=f"wizard:topic:{topic_code}", intent=intent))
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def extra_detail_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="⏭ Пропустить этот шаг", payload="wizard:extra:skip", intent=Intent.DEFAULT))
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def confirm_wizard_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="🪄 Написать сказку (−1)", payload="wizard:generate", intent=Intent.POSITIVE))
    kb.row(CallbackButton(text="🔄 Заполнить заново", payload="wizard:start", intent=Intent.DEFAULT))
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def after_tale_kb(tale_id: int):
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="✨ Создать ещё сказку", payload="wizard:start", intent=Intent.POSITIVE))
    kb.row(
        CallbackButton(text="📄 Скачать PDF ещё раз", payload=f"tales:pdf:{tale_id}", intent=Intent.DEFAULT),
        CallbackButton(text="📚 Мои сказки", payload="tales:list", intent=Intent.DEFAULT),
    )
    kb.row(
        CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
        CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT),
    )
    return kb.as_markup()


def tales_list_kb(tales: list[dict]):
    kb = InlineKeyboardBuilder()
    for t in tales:
        short_title = (t["title"] or "Сказка")[:34]
        kb.row(
            CallbackButton(
                text=f"📖 {short_title} ({t['child_name']})",
                payload=f"tales:open:{t['tale_id']}",
                intent=Intent.DEFAULT,
            )
        )
    kb.row(CallbackButton(text="🏠 Главное меню", payload="menu:home", intent=Intent.DEFAULT))
    return kb.as_markup()


def single_tale_kb(tale_id: int):
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="📄 Скачать PDF-книжку", payload=f"tales:pdf:{tale_id}", intent=Intent.POSITIVE))
    kb.row(CallbackButton(text="📖 Показать текстом в чате", payload=f"tales:text:{tale_id}", intent=Intent.DEFAULT))
    kb.row(
        CallbackButton(text="⬅️ К списку", payload="tales:list", intent=Intent.DEFAULT),
        CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT),
    )
    return kb.as_markup()


def shop_kb():
    kb = InlineKeyboardBuilder()
    for pack in TARIFF_PACKS.values():
        kb.row(
            CallbackButton(
                text=f"✨ {pack.title} — {pack.badge}",
                payload=f"shop:buy:{pack.code}",
                intent=Intent.POSITIVE if pack.code == "pack_5" else Intent.DEFAULT,
            )
        )
    kb.row(CallbackButton(text="🏠 Главное меню", payload="menu:home", intent=Intent.DEFAULT))
    return kb.as_markup()


def email_input_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="⬅️ Назад к тарифам", payload="shop:open", intent=Intent.NEGATIVE))
    return kb.as_markup()


def stub_payment_kb(payment_id: int):
    kb = InlineKeyboardBuilder()
    kb.row(
        CallbackButton(
            text="✅ Имитировать оплату (тест)",
            payload=f"pay:stub_confirm:{payment_id}",
            intent=Intent.POSITIVE,
        )
    )
    kb.row(CallbackButton(text="⬅️ Назад к тарифам", payload="shop:open", intent=Intent.NEGATIVE))
    return kb.as_markup()


def yookassa_payment_kb(payment_id: int, pay_url: str, pack_code: str):
    kb = InlineKeyboardBuilder()
    kb.row(LinkButton(text="💳 Перейти к оплате", url=pay_url))
    kb.row(
        CallbackButton(
            text="🔄 Я оплатил — проверить",
            payload=f"pay:check:{payment_id}",
            intent=Intent.POSITIVE,
        )
    )
    kb.row(
        CallbackButton(
            text="✉️ Изменить email для чека",
            payload=f"shop:change_email:{pack_code}",
            intent=Intent.DEFAULT,
        )
    )
    kb.row(CallbackButton(text="⬅️ Назад к тарифам", payload="shop:open", intent=Intent.NEGATIVE))
    return kb.as_markup()
