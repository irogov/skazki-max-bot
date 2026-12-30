from maxapi.enums.intent import Intent
from maxapi.types import CallbackButton, LinkButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from services.fairytale_properties import AGE_GROUPS, PROBLEM_TOPICS
from services.payment_service import TARIFF_PACKS, get_min_pack_price_rub

MAX_BUTTON_TEXT_LEN = 64


def format_tale_button_label(title: str | None, child_name: str | None, max_len: int = MAX_BUTTON_TEXT_LEN) -> str:
    """Formats '📖 Title (Child)' guaranteed to stay within MAX 64-character button limit."""
    clean_title = (title or "Сказка").strip() or "Сказка"
    clean_name = (child_name or "").strip()
    if clean_name:
        if len(clean_name) > 18:
            clean_name = clean_name[:17].rstrip() + "…"
        suffix = f" ({clean_name})"
    else:
        suffix = ""

    prefix = "📖 "
    budget_for_title = max_len - len(prefix) - len(suffix)
    if budget_for_title < 4:
        raw = f"{prefix}{clean_title}{suffix}"
        return raw[: max_len - 1].rstrip() + "…" if len(raw) > max_len else raw

    if len(clean_title) > budget_for_title:
        clean_title = clean_title[: budget_for_title - 1].rstrip() + "…"

    label = f"{prefix}{clean_title}{suffix}"
    return label[:max_len]


def main_menu_kb(*, show_referral: bool = True):
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="✨ Создать сказку", payload="wizard:start", intent=Intent.POSITIVE))
    kb.row(
        CallbackButton(text="📚 Мои сказки", payload="tales:list:0", intent=Intent.DEFAULT),
        CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
    )
    if show_referral:
        kb.row(
            CallbackButton(text="🎁 Сказка за друга", payload="ref:open", intent=Intent.DEFAULT),
            CallbackButton(text="ℹ️ Помощь", payload="menu:help", intent=Intent.DEFAULT),
        )
    else:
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
    kb.row(CallbackButton(text="👦👧 Несколько детей", payload="wizard:gender:group", intent=Intent.DEFAULT))
    kb.row(
        CallbackButton(text="⬅️ Назад", payload="wizard:back:age", intent=Intent.DEFAULT),
        CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE),
    )
    return kb.as_markup()


def name_input_kb():
    kb = InlineKeyboardBuilder()
    kb.row(
        CallbackButton(text="⬅️ Назад", payload="wizard:back:gender", intent=Intent.DEFAULT),
        CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE),
    )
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
    kb.row(
        CallbackButton(text="⬅️ Назад", payload="wizard:back:name", intent=Intent.DEFAULT),
        CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE),
    )
    return kb.as_markup()


def custom_problem_kb():
    kb = InlineKeyboardBuilder()
    kb.row(
        CallbackButton(text="⬅️ Назад", payload="wizard:back:topic", intent=Intent.DEFAULT),
        CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE),
    )
    return kb.as_markup()


def extra_detail_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="⏭ Пропустить этот шаг", payload="wizard:extra:skip", intent=Intent.DEFAULT))
    kb.row(
        CallbackButton(text="⬅️ Назад", payload="wizard:back:topic", intent=Intent.DEFAULT),
        CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE),
    )
    return kb.as_markup()


def confirm_wizard_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="🪄 Написать сказку (−1)", payload="wizard:generate", intent=Intent.POSITIVE))
    kb.row(
        CallbackButton(text="✏️ Изменить деталь", payload="wizard:back:extra", intent=Intent.DEFAULT),
        CallbackButton(text="🔄 Сначала", payload="wizard:start", intent=Intent.DEFAULT),
    )
    kb.row(CallbackButton(text="✖️ Отмена", payload="menu:home", intent=Intent.NEGATIVE))
    return kb.as_markup()


def after_tale_kb(
    tale_id: int,
    remaining: int = 1,
    *,
    show_referral: bool = True,
    referral_bonus: int = 1,
    min_price_rub: int | None = None,
):
    min_price = min_price_rub if min_price_rub is not None else get_min_pack_price_rub()
    ref_visible = bool(show_referral and referral_bonus > 0)

    kb = InlineKeyboardBuilder()
    if remaining > 0:
        kb.row(CallbackButton(text="✨ Создать ещё сказку", payload="wizard:start", intent=Intent.POSITIVE))
        kb.row(
            CallbackButton(text="📄 Скачать PDF ещё раз", payload=f"tales:pdf:{tale_id}", intent=Intent.DEFAULT),
            CallbackButton(text="📚 Мои сказки", payload="tales:list:0", intent=Intent.DEFAULT),
        )
        if ref_visible:
            kb.row(
                CallbackButton(text="🎁 Сказка за друга", payload="ref:open", intent=Intent.DEFAULT),
                CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
            )
            kb.row(CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT))
        else:
            kb.row(
                CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
                CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT),
            )
    else:
        kb.row(CallbackButton(text=f"💎 Пополнить баланс (от {min_price} ₽)", payload="shop:open", intent=Intent.POSITIVE))
        if ref_visible:
            kb.row(CallbackButton(text=f"🎁 Получить сказку за друга (+{referral_bonus})", payload="ref:open", intent=Intent.DEFAULT))
        kb.row(
            CallbackButton(text="📄 Скачать PDF", payload=f"tales:pdf:{tale_id}", intent=Intent.DEFAULT),
            CallbackButton(text="📚 Мои сказки", payload="tales:list:0", intent=Intent.DEFAULT),
        )
        kb.row(CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT))
    return kb.as_markup()


def tales_list_kb(tales: list[dict], page: int = 0, total_pages: int = 1):
    kb = InlineKeyboardBuilder()
    for t in tales:
        kb.row(
            CallbackButton(
                text=format_tale_button_label(t.get("title"), t.get("child_name")),
                payload=f"tales:open:{t['tale_id']}",
                intent=Intent.DEFAULT,
            )
        )
    if total_pages > 1:
        nav_buttons = []
        if page > 0:
            nav_buttons.append(
                CallbackButton(text="◀️ Назад", payload=f"tales:list:{page - 1}", intent=Intent.DEFAULT)
            )
        nav_buttons.append(
            CallbackButton(text=f"Стр. {page + 1}/{total_pages}", payload=f"tales:list:{page}", intent=Intent.DEFAULT)
        )
        if page + 1 < total_pages:
            nav_buttons.append(
                CallbackButton(text="Вперёд ▶️", payload=f"tales:list:{page + 1}", intent=Intent.DEFAULT)
            )
        kb.row(*nav_buttons)
    kb.row(CallbackButton(text="🏠 Главное меню", payload="menu:home", intent=Intent.DEFAULT))
    return kb.as_markup()


def single_tale_kb(tale_id: int):
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="📄 Скачать PDF-книжку", payload=f"tales:pdf:{tale_id}", intent=Intent.POSITIVE))
    kb.row(CallbackButton(text="📖 Показать текстом в чате", payload=f"tales:text:{tale_id}", intent=Intent.DEFAULT))
    kb.row(
        CallbackButton(text="⬅️ К списку", payload="tales:list:0", intent=Intent.DEFAULT),
        CallbackButton(text="🏠 Меню", payload="menu:home", intent=Intent.DEFAULT),
    )
    return kb.as_markup()


def shop_kb(*, show_referral: bool = True, referral_bonus: int = 1):
    kb = InlineKeyboardBuilder()
    for pack in TARIFF_PACKS.values():
        kb.row(
            CallbackButton(
                text=f"✨ {pack.title} — {pack.badge}",
                payload=f"shop:buy:{pack.code}",
                intent=Intent.POSITIVE if pack.code == "pack_3" else Intent.DEFAULT,
            )
        )
    if show_referral and referral_bonus > 0:
        kb.row(CallbackButton(text=f"🎁 Получить +{referral_bonus} за друга", payload="ref:open", intent=Intent.DEFAULT))
    kb.row(CallbackButton(text="🏠 Главное меню", payload="menu:home", intent=Intent.DEFAULT))
    return kb.as_markup()


def referral_kb():
    kb = InlineKeyboardBuilder()
    kb.row(CallbackButton(text="✨ Создать сказку", payload="wizard:start", intent=Intent.POSITIVE))
    kb.row(
        CallbackButton(text="💎 Купить сказки", payload="shop:open", intent=Intent.DEFAULT),
        CallbackButton(text="🏠 Главное меню", payload="menu:home", intent=Intent.DEFAULT),
    )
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


def yookassa_payment_kb(payment_id: int, pay_url: str, pack_code: str, show_change_email: bool = True):
    kb = InlineKeyboardBuilder()
    kb.row(LinkButton(text="💳 Перейти к оплате (СБП / карта)", url=pay_url))
    kb.row(
        CallbackButton(
            text="🔄 Я оплатил — проверить",
            payload=f"pay:check:{payment_id}",
            intent=Intent.POSITIVE,
        )
    )
    if show_change_email:
        kb.row(
            CallbackButton(
                text="✉️ Изменить email для чека",
                payload=f"shop:change_email:{pack_code}",
                intent=Intent.DEFAULT,
            )
        )
    kb.row(CallbackButton(text="⬅️ Назад к тарифам", payload="shop:open", intent=Intent.NEGATIVE))
    return kb.as_markup()
