import random
from openai import AsyncOpenAI

from services.fairytale_properties import AGE_GROUPS, PROBLEM_TOPICS

SYSTEM_PROMPT = (
    "Ты — добрый детский писатель и бережный сказкотерапевт в традиции русских народных сказок. "
    "Пиши живым, образным, тёплым русским языком. "
    "Главным героем сказки всегда является сам ребёнок. "
    "Используй классическую сказочную композицию Проппа незаметно и органично, "
    "НИКОГДА не упоминай Проппа, термины сказкотерапии или морализаторские нотации. "
    "Не стыди и не пугай ребёнка: пусть он сам через игру, любопытство и дружбу с русским сказочным "
    "помощником придёт к нужному поступку.\n"
    "Строгий формат ответа:\n"
    "Первая строка: НАЗВАНИЕ: <короткое красивое название сказки>\n"
    "Вторая строка: пустая\n"
    "Далее: текст сказки, разбитый на удобные абзацы. Не используй символы Markdown (*, #, _)."
)


def build_story_prompt(
    age_group: int,
    child_name: str,
    child_gender: str,
    problem_topic: str,
    problem_text: str,
    extra_detail: str | None = None,
) -> str:
    age_cfg = AGE_GROUPS[age_group]
    topic_cfg = PROBLEM_TOPICS.get(problem_topic, PROBLEM_TOPICS["magic"])

    helper = random.choice(topic_cfg["helpers"])
    item_name, item_use = random.choice(topic_cfg["items"])
    gender_word = "мальчик" if child_gender == "boy" else "девочка"

    lines = [
        f"Напиши персональную русскую сказку для ребёнка: {gender_word} по имени {child_name}.",
        f"Возрастная группа: {age_cfg['min_age']}–{age_cfg['max_age']} лет.",
        f"Ситуация, которую мягко помогает прожить сказка: {problem_text}.",
        f"Сказочный помощник из русского фольклора: {helper}.",
        f"Волшебный предмет (вплети органично, если уместно): {item_name} — {item_use}.",
        f"Объём: примерно {age_cfg['min_words']}–{age_cfg['max_words']} слов.",
        f"Особенности стиля: {age_cfg['specials']}",
    ]
    if extra_detail and extra_detail.strip():
        lines.append(
            f"Обязательно бережно вплети в сказку любимую деталь ребёнка: {extra_detail.strip()}."
        )
    lines.append("Верни только заголовок по формату НАЗВАНИЕ: ... и текст самой сказки.")
    return "\n".join(lines)


def ultra_clean(text: str) -> str:
    cleaned = (
        text.replace("**", "")
        .replace("__", "")
        .replace("###", "")
        .replace("##", "")
        .replace("#", "")
    )
    lines = [line.strip() for line in cleaned.splitlines()]
    normalized: list[str] = []
    prev_empty = False
    for line in lines:
        if not line:
            if not prev_empty and normalized:
                normalized.append("")
            prev_empty = True
        else:
            normalized.append(line)
            prev_empty = False
    return "\n".join(normalized).strip()


def parse_story_response(raw_text: str, child_name: str) -> tuple[str, str]:
    cleaned = ultra_clean(raw_text)
    lines = cleaned.splitlines()
    title = f"Волшебная сказка для {child_name}"
    body_lines = lines

    if lines:
        first = lines[0].strip()
        if first.upper().startswith("НАЗВАНИЕ:"):
            candidate = first.split(":", 1)[1].strip(" «»\"'")
            if candidate:
                title = candidate
            body_lines = lines[1:]
        elif len(first) <= 90 and not first.endswith((".", "!", "?")) and len(lines) > 2:
            title = first.strip(" «»\"'")
            body_lines = lines[1:]

    body = "\n".join(body_lines).strip()
    return title, body


async def generate_personalized_story(
    client: AsyncOpenAI,
    model: str,
    age_group: int,
    child_name: str,
    child_gender: str,
    problem_topic: str,
    problem_text: str,
    extra_detail: str | None = None,
) -> tuple[str, str]:
    user_prompt = build_story_prompt(
        age_group=age_group,
        child_name=child_name,
        child_gender=child_gender,
        problem_topic=problem_topic,
        problem_text=problem_text,
        extra_detail=extra_detail,
    )
    request_kwargs = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": 3000,
        "temperature": 0.85,
    }
    if "deepseek" in model.lower():
        request_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

    response = await client.chat.completions.create(**request_kwargs)
    raw_content = response.choices[0].message.content or ""
    return parse_story_response(raw_content, child_name)


def _get_part_text(text: str, start: int, size: int) -> tuple[str, int]:
    end_signs = {".", "!", "?", ";", ":"}
    end_pos = min(start + size, len(text))
    if end_pos >= len(text):
        return text[start:end_pos].rstrip(), end_pos - start

    chunk = text[start:end_pos]
    nl_pos = chunk.rfind("\n\n")
    if nl_pos > size // 2:
        return chunk[:nl_pos].rstrip(), nl_pos + 2

    for i in range(len(chunk) - 1, 20, -1):
        if chunk[i] in end_signs:
            page_end = i + 1
            while page_end < len(chunk) and chunk[page_end].isspace():
                page_end += 1
            return chunk[:page_end].rstrip(), page_end

    return chunk.rstrip(), len(chunk)


def prepare_book(text: str, page_size: int = 3500) -> list[str]:
    """Разбивает длинную сказку на сообщения с запасом под лимит MAX (4000 символов)."""
    pages: list[str] = []
    start = 0
    while start < len(text):
        page_text, actual_size = _get_part_text(text, start, page_size)
        if page_text.strip():
            pages.append(page_text.strip())
        if actual_size <= 0:
            break
        start += actual_size
    return pages
