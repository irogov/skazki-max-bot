from services.payment_service import TARIFF_PACKS, TariffPack


def format_balance_word(n: int) -> str:
    if 11 <= n % 100 <= 19:
        return f"{n} сказок"
    last = n % 10
    if last == 1:
        return f"{n} сказка"
    if 2 <= last <= 4:
        return f"{n} сказки"
    return f"{n} сказок"


def format_referral_text(
    *,
    ref_link_escaped: str,
    referrer_bonus: int,
    invited_bonus: int,
    max_rewards: int,
    invited_total: int,
    rewarded_count: int,
    credits_earned: int,
) -> str:
    if referrer_bonus <= 0 or max_rewards <= 0:
        return (
            "🎁 <b>Реферальная программа</b>\n\n"
            "Сейчас бонусная программа за приглашение друзей временно отключена.\n"
            "Вы всегда можете пополнить баланс в разделе «💎 Купить сказки»."
        )

    bonus_word = format_balance_word(referrer_bonus)
    earned_word = format_balance_word(credits_earned)
    left_rewards = max(0, max_rewards - rewarded_count)

    if left_rewards == 0:
        offer_block = (
            f"• Вы уже получили максимум бонусных сказок (<b>{rewarded_count}/{max_rewards}</b>) — "
            "спасибо, что делитесь ботом!\n"
            "• Вы всё равно можете отправлять ссылку друзьям, чтобы они попробовали свою первую сказку."
        )
    elif invited_bonus > 0:
        invited_word = format_balance_word(invited_bonus)
        offer_block = (
            f"• Друг получит <b>+{invited_word}</b> в подарок при старте.\n"
            f"• Как только друг создаст свою первую сказку, вам автоматически начислится "
            f"<b>+{bonus_word}</b> (осталось доступных бонусов: <b>{left_rewards}</b> из {max_rewards})."
        )
    else:
        offer_block = (
            "• Друг переходит по ссылке и создаёт свою первую бесплатную сказку.\n"
            f"• Сразу после этого вам автоматически начисляется <b>+{bonus_word}</b> "
            f"(всего можно получить до <b>{max_rewards}</b> бонусных сказок, осталось: <b>{left_rewards}</b>)."
        )

    if invited_bonus > 0:
        share_copy = (
            "Нашла классного бота — за минуту сочиняет персональную русскую сказку про ребёнка "
            "(можно вписать любимую игрушку или питомца) и сразу делает PDF-книжку с картинкой. "
            f"По моей ссылке дарят дополнительную бесплатную сказку: {ref_link_escaped}"
        )
    else:
        share_copy = (
            "Нашла классного бота — за минуту сочиняет персональную русскую сказку про ребёнка "
            "(можно вписать любимую игрушку или питомца) и сразу делает PDF-книжку с картинкой. "
            f"Попробуйте первую сказку бесплатно: {ref_link_escaped}"
        )

    return (
        "🎁 <b>Бесплатные сказки за друзей!</b>\n\n"
        "Поделитесь своей персональной ссылкой с подругой или в родительском чате:\n"
        f"{offer_block}\n\n"
        "📊 <b>Ваша статистика:</b>\n"
        f"• Перешли по ссылке: <b>{invited_total}</b>\n"
        f"• Создали сказку (зачтено): <b>{rewarded_count}/{max_rewards}</b>\n"
        f"• Получено бонусов: <b>{earned_word}</b>\n\n"
        "🔗 <b>Ваша ссылка для приглашения:</b>\n"
        f"<code>{ref_link_escaped}</code>\n\n"
        "💬 <b>Готовый текст (можно скопировать и переслать):</b>\n"
        f"<i>{share_copy}</i>"
    )


def build_no_credits_text(
    packs: dict[str, TariffPack] | None = None,
    *,
    show_referral: bool = True,
    referral_bonus: int = 1,
) -> str:
    items = packs if packs is not None else TARIFF_PACKS
    lines = [
        "✨ Бесплатные сказки на балансе закончились (0).\n",
        "Выберите пакет — оплата через <b>СБП или карту</b> в ЮKassa:",
    ]
    for p in items.values():
        lines.append(f"• <b>{p.title}</b> — {p.badge}")
    if show_referral and referral_bonus > 0:
        lines.append(
            f"\n🎁 Или нажмите <b>«Получить +{format_balance_word(referral_bonus)} за друга»</b> ниже."
        )
    return "\n".join(lines)


def build_help_text(*, show_referral: bool = True) -> str:
    base = (
        "ℹ️ <b>Как работает бот:</b>\n\n"
        "1. Нажмите «✨ Создать сказку».\n"
        "2. Выберите возраст, пол (или «Несколько детей») и напишите имя.\n"
        "3. Выберите ситуацию из списка или опишите свою.\n"
        "4. По желанию добавьте любимую игрушку, питомца или увлечение.\n\n"
        "Обычно через 15–45 секунд вы получите текст сказки в чат и готовую иллюстрированную PDF-книжку.\n"
        "Все созданные сказки сохраняются в разделе «📚 Мои сказки» — их можно перечитывать и скачивать бесплатно."
    )
    if show_referral:
        base += (
            "\n\n🎁 <b>Бесплатные сказки:</b> пригласите друзей по ссылке из раздела «🎁 Сказка за друга» — "
            "после первой сказки друга вам начислится бонус."
        )
    return base


WELCOME_NEW = (
    "👋 Привет! Я сочиняю <b>персональные русские сказки</b> про вашего ребёнка "
    "и сразу оформляю их в красивую <b>PDF-книжку</b> с иллюстрацией.\n\n"
    "Сказки мягко помогают в бытовых ситуациях — без нотаций и слёз: "
    "лечь спать, вкусно поесть, убрать игрушки, почистить зубы или подружиться с темнотой.\n\n"
    "🎁 Вам начислено <b>{credits_text} бесплатно</b> на пробу.\n"
    "Нажмите зелёную кнопку <b>«✨ Создать сказку»</b> ниже:"
)

WELCOME_NEW_REFERRED = (
    "👋 Привет! Я сочиняю <b>персональные русские сказки</b> про вашего ребёнка "
    "и сразу оформляю их в красивую <b>PDF-книжку</b> с иллюстрацией.\n\n"
    "Сказки мягко помогают в бытовых ситуациях — без нотаций и слёз: "
    "лечь спать, вкусно поесть, убрать игрушки, почистить зубы или подружиться с темнотой.\n\n"
    "🎁 Вы пришли по приглашению друга — вам начислено <b>{credits_text} бесплатно</b>!\n"
    "Нажмите зелёную кнопку <b>«✨ Создать сказку»</b> ниже:"
)

WELCOME_BACK = (
    "📖 С возвращением в «Сказки и байки»!\n\n"
    "Доступно на балансе: <b>{credits_text}</b>.\n"
    "Нажмите «✨ Создать сказку», чтобы сочинить новую историю с PDF-книжкой."
)

HELP_TEXT = build_help_text(show_referral=True)
NO_CREDITS_TEXT = build_no_credits_text(TARIFF_PACKS, show_referral=True, referral_bonus=1)

FREE_TEXT_HINT = (
    "Чтобы создать персональную сказку, нажмите зелёную кнопку <b>«✨ Создать сказку»</b> ниже — "
    "бот по шагам спросит возраст, имя ребёнка и ситуацию 👇"
)
