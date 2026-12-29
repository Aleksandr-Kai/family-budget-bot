"""
Этап 1-2 плана превращения бота в агента: описание инструментов (tools) и
цикл agent_turn() с function calling через Gemini.

Этот модуль НЕ подключён к bot.py и не вызывается в проде — это отдельный,
тестируемый локально контур. Подключение произойдёт отдельным шагом, под
feature-флагом, только после того, как это будет проверено и одобрено.
"""

import asyncio
import html
import json
import logging
import os
import tempfile
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont
from google.genai import types as genai_types

import bot

logger = logging.getLogger(__name__)

# Блокировка по chat_id: если пользователь шлёт несколько сообщений подряд, не
# дожидаясь ответа, обработка идёт строго по очереди. Без этого вторая
# параллельная обработка читает историю диалога до того, как первая сохранит
# свой ответ, видит там "повисшее" сообщение без ответа и повторно его
# обрабатывает — например, дважды записывает одну и ту же трату.
_chat_locks: dict[int, asyncio.Lock] = {}


def _get_chat_lock(chat_id: int) -> asyncio.Lock:
    lock = _chat_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[chat_id] = lock
    return lock

# ---------------------------------------------------------------------------
# Хранилище истории диалога с агентом (отдельная таблица, не трогает
# существующие данные бота).
# ---------------------------------------------------------------------------


def init_agent_db():
    conn = bot.get_conn()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def save_agent_message(chat_id: int, role: str, content: str):
    conn = bot.get_conn()
    conn.execute(
        "INSERT INTO agent_messages (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (chat_id, role, content, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def get_recent_agent_history(chat_id: int, limit: int = 12) -> list:
    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT role, content FROM agent_messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
        (chat_id, limit),
    ).fetchall()
    conn.close()
    return [(r["role"], r["content"]) for r in reversed(rows)]


# ---------------------------------------------------------------------------
# Описание инструментов (function declarations) для Gemini.
# ---------------------------------------------------------------------------

TOOL_RECORD_EXPENSE = genai_types.FunctionDeclaration(
    name="record_expense",
    description=(
        "Записать одну трату в базу. Используй, когда пользователь сообщает о покупке "
        "или оплате. Категория определяется автоматически, если не передана."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "amount": genai_types.Schema(type=genai_types.Type.NUMBER, description="Сумма траты"),
            "description": genai_types.Schema(
                type=genai_types.Type.STRING, description="Название товара или услуги"
            ),
            "category": genai_types.Schema(
                type=genai_types.Type.STRING,
                description=(
                    "Категория — только если пользователь явно её назвал, и только одна из "
                    "уже существующих категорий (см. системную инструкцию). Если нужной "
                    "категории нет в списке — не придумывай и не передавай сюда новое "
                    "название, сначала создай категорию через create_category. Если "
                    "пользователь категорию не называл — не передавай поле вовсе, "
                    "определится автоматически."
                ),
            ),
        },
        required=["amount", "description"],
    ),
)

TOOL_LIST_RECENT_EXPENSES = genai_types.FunctionDeclaration(
    name="list_recent_expenses",
    description=(
        "Показать траты за календарный диапазон дат (с полуночи date_from до "
        "полуночи после date_to, обе границы включительно). Это общий семейный "
        "бюджет — инструмент возвращает траты ВСЕХ участников (не только того, "
        "кто сейчас пишет агенту), у каждой траты есть поле added_by с именем "
        "того, кто её добавил; если пользователь спрашивает про конкретного "
        "человека («что потратила Ольга») — сам отфильтруй результат по added_by, "
        "отдельного параметра для этого нет. "
        "Для отчётного периода передавай его даты из системной инструкции. "
        "Диапазон дат — универсальный способ: сам вычисли date_from/date_to из "
        "текущей даты (она есть в системной инструкции) и того, как пользователь "
        "описал период — «вчера», «11 декабря», «позавчера», «с 1 по 5 декабря», "
        "«на прошлой неделе», «за последние 3 дня» — всё это просто разные способы "
        "получить даты, не привязывайся к конкретным словам. Если указать только "
        "date_from — считается один день. Без аргументов — сегодня."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "date_from": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Начало диапазона, включительно, формат YYYY-MM-DD",
            ),
            "date_to": genai_types.Schema(
                type=genai_types.Type.STRING,
                description=(
                    "Конец диапазона, включительно, формат YYYY-MM-DD. "
                    "Если не передать — равен date_from (один день)."
                ),
            ),
        },
    ),
)

TOOL_SHOW_CATEGORY_REPORT = genai_types.FunctionDeclaration(
    name="show_category_report",
    description=(
        "Отправить пользователю готовый отчёт о расходах за диапазон дат, "
        "сгруппированный по категориям, с общим итогом и итогами по людям. Это "
        "способ по умолчанию для отчёта за отчётный период, неделю, месяц и любой "
        "другой диапазон из нескольких дней, если пользователь не просил каждую "
        "трату по отдельности. Отчёт отправляется сам — не пересказывай его. Если "
        "такой отчёт просят картинкой (в том числе «покажи это картинкой» после "
        "него), вызови этот инструмент один раз с as_image=true и теми же датами — "
        "render_table_as_image для него не нужен."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "date_from": genai_types.Schema(
                type=genai_types.Type.STRING, description="Начало, включительно, YYYY-MM-DD"
            ),
            "date_to": genai_types.Schema(
                type=genai_types.Type.STRING, description="Конец, включительно, YYYY-MM-DD"
            ),
            "added_by": genai_types.Schema(
                type=genai_types.Type.STRING,
                description=(
                    "Только траты этого человека — имя как в поле added_by. "
                    "Не передавай, если нужен отчёт по всей семье."
                ),
            ),
            "as_image": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description="true — прислать только картинкой, без текстового отчёта",
            ),
        },
        required=["date_from", "date_to"],
    ),
)

TOOL_EDIT_EXPENSE = genai_types.FunctionDeclaration(
    name="edit_expense",
    description=(
        "Исправить одну уже существующую трату пользователя: сумму, название или "
        "категорию. Используй ТОЛЬКО когда пользователь явно просит исправить/поменять "
        "ранее записанную трату — не вызывай этот инструмент просто потому, что новая "
        "трата называется так же, как более ранняя (это обычная ситуация, например "
        "«овощи» покупают не один раз в день) — такое сообщение нужно записывать как "
        "новую трату через record_expense. "
        "Передавай только то поле, которое нужно поменять. ВАЖНО: если пользователь "
        "назвал словами, какую трату правит (например «исправь госпошлину» или "
        "«поправь сумму за хлеб»), обязательно передай это название в target_description "
        "— иначе может по ошибке исправиться более поздняя трата, а не та, что названа. "
        "target_description не передавай только если пользователь явно имеет в виду "
        "самую последнюю добавленную трату, не называя её. Если пользователь заодно "
        "назвал текущую сумму трат (например «исправь торт, у меня было 100» — тут 100 "
        "это target_amount), передай её в target_amount: инструмент сверит её с "
        "фактической суммой и вернёт needs_confirmation, если они не совпадают — это "
        "защита от правки не той траты, если пользователь ошибся/забыл сумму."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "target_description": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Название/описание той траты, которую правим, если пользователь его назвал",
            ),
            "target_amount": genai_types.Schema(
                type=genai_types.Type.NUMBER,
                description="Сумма, которую назвал пользователь для этой траты (для проверки, та ли это трата)",
            ),
            "new_amount": genai_types.Schema(type=genai_types.Type.NUMBER),
            "new_description": genai_types.Schema(type=genai_types.Type.STRING),
            "new_category": genai_types.Schema(
                type=genai_types.Type.STRING,
                description=(
                    "Новая категория — только одна из уже существующих (см. системную "
                    "инструкцию). Если нужной нет — сначала вызови create_category."
                ),
            ),
            "confirm": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description=(
                    "true только после того, как пользователь подтвердил правку несмотря "
                    "на несовпадение target_amount с фактической суммой"
                ),
            ),
        },
    ),
)

TOOL_DELETE_LAST_EXPENSE = genai_types.FunctionDeclaration(
    name="delete_expense",
    description=(
        "Удалить одну трату пользователя. ВАЖНО: если пользователь назвал, какую "
        "трату удалить, передай её название в target_description — иначе может "
        "удалиться не та (более поздняя) трата. Если пользователь заодно назвал сумму "
        "этой траты (например «удали торт на 100 рублей» — тут 100 это target_amount), "
        "передай её в target_amount: инструмент сверит её с фактической суммой и "
        "вернёт needs_confirmation, если они не совпадают — не ту трату мог вспомнить "
        "пользователь (например, она уже была исправлена раньше)."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "target_description": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Название/описание той траты, которую удаляем, если пользователь его назвал",
            ),
            "target_amount": genai_types.Schema(
                type=genai_types.Type.NUMBER,
                description="Сумма, которую назвал пользователь для этой траты (для проверки, та ли это трата)",
            ),
            "confirm": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description=(
                    "true только после того, как пользователь подтвердил удаление несмотря "
                    "на несовпадение target_amount с фактической суммой"
                ),
            ),
        },
    ),
)

TOOL_ADD_SHOPPING_ITEMS = genai_types.FunctionDeclaration(
    name="add_shopping_items",
    description="Добавить один или несколько товаров в список покупок.",
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "items": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
                description="Список названий товаров",
            ),
        },
        required=["items"],
    ),
)

TOOL_MARK_SHOPPING_DONE = genai_types.FunctionDeclaration(
    name="mark_shopping_items_done",
    description="Отметить товары в списке покупок как купленные.",
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "items": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
            ),
        },
        required=["items"],
    ),
)

TOOL_DELETE_SHOPPING_ITEMS = genai_types.FunctionDeclaration(
    name="delete_shopping_items",
    description="Удалить (не отмечая купленным, а полностью убрать) один или несколько пунктов из списка покупок.",
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "items": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
            ),
        },
        required=["items"],
    ),
)

TOOL_GET_SHOPPING_LIST = genai_types.FunctionDeclaration(
    name="get_shopping_list",
    description="Показать текущий список покупок.",
    parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
)

TOOL_GET_BALANCE = genai_types.FunctionDeclaration(
    name="get_balance",
    description="Показать личный бюджет пользователя и остаток общего семейного бюджета.",
    parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
)

TOOL_GET_BUDGET_HISTORY = genai_types.FunctionDeclaration(
    name="get_budget_history",
    description=(
        "Показать историю изменений личного бюджета пользователя: когда и сколько "
        "добавлялось, вычиталось, переводилось или обнулялось при смене отчётного периода."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "limit": genai_types.Schema(
                type=genai_types.Type.INTEGER,
                description="Сколько последних записей показать (по умолчанию 10)",
            ),
        },
    ),
)

TOOL_SET_PERSONAL_BUDGET = genai_types.FunctionDeclaration(
    name="set_personal_budget",
    description=(
        "Задать или изменить личный бюджет пользователя на текущий отчётный период. "
        "amount_text — как сказал пользователь: точное число ('5000') — задаёт новую "
        "сумму, либо со знаком ('+500', '-200') — изменяет текущий бюджет на эту "
        "величину. Изменение со знаком сработает только если бюджет уже задан в этом "
        "отчётном периоде — если нет, инструмент вернёт ошибку с объяснением, что надо "
        "передать точную сумму."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "amount_text": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Сумма как есть в сообщении пользователя, например '5000' или '+500'",
            ),
        },
        required=["amount_text"],
    ),
)

TOOL_TRANSFER_PERSONAL_BUDGET = genai_types.FunctionDeclaration(
    name="transfer_personal_budget",
    description=(
        "Перевести часть личного бюджета пользователя другому члену семьи — это "
        "реальное перемещение денег между людьми, поэтому инструмент ТРЕБУЕТ "
        "подтверждения: первый вызов (без confirm) ничего не переводит, только "
        "возвращает needs_confirmation=true и готовый текст вопроса. Перескажи его "
        "пользователю и вызови инструмент снова с confirm=true только после явного "
        "согласия пользователя в ответном сообщении."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "to_name": genai_types.Schema(
                type=genai_types.Type.STRING, description="Имя члена семьи, которому переводим"
            ),
            "amount": genai_types.Schema(type=genai_types.Type.NUMBER),
            "confirm": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description="true только после явного подтверждения пользователем",
            ),
        },
        required=["to_name", "amount"],
    ),
)

TOOL_CREATE_CATEGORY = genai_types.FunctionDeclaration(
    name="create_category",
    description=(
        "Создать новую категорию трат. Инструмент сам проверяет, нет ли уже "
        "похожей по смыслу категории среди существующих. Если похожая найдена, "
        "вернёт needs_confirmation=true, название похожей категории и причину — "
        "в этом случае категория НЕ создаётся, а тебе нужно пересказать это "
        "пользователю и спросить, создавать ли всё равно отдельную новую, или "
        "использовать существующую. Если пользователь подтвердит создание — "
        "вызови этот же инструмент повторно с confirm=true."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "name": genai_types.Schema(type=genai_types.Type.STRING, description="Название новой категории"),
            "confirm": genai_types.Schema(
                type=genai_types.Type.BOOLEAN,
                description=(
                    "true только если пользователь уже подтвердил создание после "
                    "предупреждения о похожей категории"
                ),
            ),
        },
        required=["name"],
    ),
)

TOOL_RENDER_REPORT_AS_MESSAGE = genai_types.FunctionDeclaration(
    name="render_report_as_message",
    description=(
        "Показать список/отчёт (заголовки + строки) отформатированным сообщением с "
        "выровненными колонками — именно так показывает отчёты старый бот (моноширинный "
        "блок в Telegram). Используй это как основной, предпочтительный способ ответа "
        "на любой вопрос со списком или таблицей данных — траты, история бюджета, "
        "остатки по людям, список покупок и т.п. — вместо того чтобы пересказывать "
        "строки обычным текстом. Не придумывай данные: headers и rows должны быть "
        "построены из того, что уже получено другими инструментами в этом диалоге, а не "
        "из памяти — если нужных данных ещё нет, сначала вызови соответствующий "
        "инструмент (например list_recent_expenses или get_budget_history), и только "
        "потом render_report_as_message. footer_lines — опциональные строки под "
        "таблицей без колонок (например «Итого: 1864»). Длинные отчёты автоматически "
        "разбиваются на несколько сообщений и будут отправлены пользователю сами после "
        "вызова — тебе нужно только коротко подтвердить текстом, не пересказывая "
        "содержимое. Для рендера в картинку (render_table_as_image) используй только "
        "когда пользователь явно попросил именно картинку/изображение."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "title": genai_types.Schema(
                type=genai_types.Type.STRING, description="Заголовок отчёта (опционально)"
            ),
            "headers": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
                description="Названия столбцов",
            ),
            "rows": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(
                    type=genai_types.Type.ARRAY,
                    items=genai_types.Schema(type=genai_types.Type.STRING),
                ),
                description="Строки таблицы: каждая строка — массив значений в том же порядке, что headers",
            ),
            "footer_lines": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
                description="Опциональные строки итогов под таблицей, без колонок",
            ),
        },
        required=["headers", "rows"],
    ),
)

TOOL_RENDER_TABLE_AS_IMAGE = genai_types.FunctionDeclaration(
    name="render_table_as_image",
    description=(
        "Отрисовать таблицу (заголовки + строки) в виде одной или нескольких "
        "картинок фиксированного размера. Используй ТОЛЬКО когда пользователь явно "
        "попросил показать информацию именно картинкой/изображением — для обычных "
        "списков и отчётов используй render_report_as_message, он читается лучше и "
        "привычнее. Не придумывай данные: headers и rows должны быть "
        "построены из того, что уже получено другими инструментами в этом диалоге "
        "(список трат, история бюджета, список покупок и т.п.), а не из памяти — если "
        "нужных данных ещё нет, сначала вызови соответствующий инструмент (например "
        "list_recent_expenses или get_budget_history), и только потом render_table_as_image. "
        "Длинные таблицы автоматически разбиваются на несколько картинок и будут "
        "отправлены пользователю сами после вызова — тебе нужно только коротко "
        "подтвердить текстом, не пересказывая содержимое таблицы."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "title": genai_types.Schema(
                type=genai_types.Type.STRING, description="Заголовок таблицы (опционально)"
            ),
            "headers": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(type=genai_types.Type.STRING),
                description="Названия столбцов",
            ),
            "rows": genai_types.Schema(
                type=genai_types.Type.ARRAY,
                items=genai_types.Schema(
                    type=genai_types.Type.ARRAY,
                    items=genai_types.Schema(type=genai_types.Type.STRING),
                ),
                description="Строки таблицы: каждая строка — массив значений в том же порядке, что headers",
            ),
        },
        required=["headers", "rows"],
    ),
)

TOOL_RESTART_MINIAPP = genai_types.FunctionDeclaration(
    name="restart_miniapp",
    description=(
        "Перезапустить backend и Cloudflare-туннель Telegram Mini App — "
        "используй, когда пользователь жалуется, что Mini App (веб-отчёт/приложение "
        "в Telegram) не открывается или недоступен. Доступно ТОЛЬКО администратору — "
        "если вызовет кто-то другой, инструмент вернёт ошибку, которую нужно "
        "просто передать пользователю как есть."
    ),
    parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
)

ALL_TOOLS = genai_types.Tool(
    function_declarations=[
        TOOL_RECORD_EXPENSE,
        TOOL_LIST_RECENT_EXPENSES,
        TOOL_SHOW_CATEGORY_REPORT,
        TOOL_EDIT_EXPENSE,
        TOOL_DELETE_LAST_EXPENSE,
        TOOL_ADD_SHOPPING_ITEMS,
        TOOL_MARK_SHOPPING_DONE,
        TOOL_DELETE_SHOPPING_ITEMS,
        TOOL_GET_SHOPPING_LIST,
        TOOL_GET_BALANCE,
        TOOL_GET_BUDGET_HISTORY,
        TOOL_CREATE_CATEGORY,
        TOOL_SET_PERSONAL_BUDGET,
        TOOL_TRANSFER_PERSONAL_BUDGET,
        TOOL_RENDER_REPORT_AS_MESSAGE,
        TOOL_RENDER_TABLE_AS_IMAGE,
        TOOL_RESTART_MINIAPP,
    ]
)


# ---------------------------------------------------------------------------
# Защита от денежных ошибок: разумные границы суммы траты. Инструменты,
# которые двигают деньги между людьми (перевод/установка личного бюджета),
# агенту намеренно не описаны выше — только просмотр и мелкая правка/запись
# своих же трат и список покупок.
# ---------------------------------------------------------------------------

MAX_REASONABLE_EXPENSE_AMOUNT = 50000


# ---------------------------------------------------------------------------
# Реализация инструментов — тонкие обёртки над существующими функциями bot.py.
# Каждая принимает (chat_id, who, args) и возвращает JSON-совместимый dict.
# ---------------------------------------------------------------------------


def _resolve_existing_category(name: str):
    """Ищет категорию среди уже существующих (регистронезависимо). Возвращает
    каноническое название или None, если такой категории ещё нет."""
    name = (name or "").strip()
    if not name:
        return None
    for existing in bot.get_categories():
        if existing.lower() == name.lower():
            return existing
    return None


async def _tool_record_expense(chat_id: int, who: str, args: dict) -> dict:
    amount = float(args["amount"])
    if amount <= 0 or amount > MAX_REASONABLE_EXPENSE_AMOUNT:
        return {
            "ok": False,
            "error": (
                f"Сумма {amount} выглядит подозрительно (должна быть больше 0 и не "
                f"больше {MAX_REASONABLE_EXPENSE_AMOUNT}). Переспроси у пользователя сумму, "
                "не записывай трату."
            ),
        }
    description = str(args["description"]).strip()
    explicit_category = str(args.get("category") or "").strip()
    if explicit_category:
        category = _resolve_existing_category(explicit_category)
        if category is None:
            return {
                "ok": False,
                "error": (
                    f"Категории «{explicit_category}» не существует. Сначала создай её "
                    "через create_category (он сам проверит на похожие), либо используй "
                    "одну из существующих категорий из системной инструкции."
                ),
            }
    else:
        category = await bot.determine_category(description)
    expense_id = bot.add_expense(chat_id, who, amount, description, category)
    remaining = None
    budget = bot.get_personal_budget(chat_id)
    if budget:
        spent = bot.get_spent_since_by_chat(chat_id, bot.current_period_start())
        remaining = round(budget["amount"] - spent, 1)
    return {
        "ok": True,
        "expense_id": expense_id,
        "amount": amount,
        "description": description,
        "category": category,
        "remaining_personal_budget": remaining,
    }


def _get_last_expense_id(chat_id: int):
    """chat_id не используется для фильтрации — бюджет общий на всю семью
    (см. CLAUDE.md), "последняя трата" означает последнюю трату любого
    участника, а не только того, кто сейчас пишет агенту."""
    conn = bot.get_conn()
    row = conn.execute("SELECT id FROM expenses ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return row["id"] if row else None


def _find_target_expense_id(chat_id: int, target_description: str):
    """Ищет трату по названию среди последних записей ВСЕЙ семьи (не только
    того чата, который сейчас пишет агенту — бюджет общий, см. CLAUDE.md):
    сначала точное вхождение подстроки, затем нечёткое совпадение через
    difflib. Если target_description не передан — откатывается на последнюю
    добавленную трату (старое поведение, годится только когда пользователь
    явно не называл, какую трату имеет в виду)."""
    target_description = (target_description or "").strip()
    if not target_description:
        return _get_last_expense_id(chat_id)

    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT id, description FROM expenses ORDER BY id DESC LIMIT 30",
    ).fetchall()
    conn.close()
    if not rows:
        return None

    target_lower = target_description.lower()
    for r in rows:
        desc_lower = r["description"].strip().lower()
        if target_lower in desc_lower or desc_lower in target_lower:
            return r["id"]

    import difflib

    descriptions = [r["description"] for r in rows]
    matches = difflib.get_close_matches(target_description, descriptions, n=1, cutoff=0.6)
    if matches:
        for r in rows:
            if r["description"] == matches[0]:
                return r["id"]

    return None


async def _tool_list_recent_expenses(chat_id: int, who: str, args: dict) -> dict:
    from datetime import timedelta

    date_from_str = (args.get("date_from") or "").strip()
    date_to_str = (args.get("date_to") or "").strip()

    try:
        if date_from_str:
            day_start = datetime.strptime(date_from_str, "%Y-%m-%d")
        else:
            day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = (
            datetime.strptime(date_to_str, "%Y-%m-%d") if date_to_str else day_start
        ) + timedelta(days=1)
    except ValueError:
        return {
            "ok": False,
            "error": "Неверный формат даты в date_from/date_to — нужен YYYY-MM-DD.",
        }

    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT e.id, e.amount, e.description, e.added_by, c.name AS category "
        "FROM expenses e LEFT JOIN categories c ON e.category_id = c.id "
        "WHERE e.created_at >= ? AND e.created_at < ? ORDER BY e.id",
        (day_start.isoformat(), day_end.isoformat()),
    ).fetchall()
    conn.close()
    items = [
        {
            "id": r["id"],
            "amount": r["amount"],
            "description": r["description"],
            "category": r["category"],
            "added_by": r["added_by"],
        }
        for r in rows
    ]
    by_person, by_category = {}, {}
    for r in rows:
        person = r["added_by"] or "неизвестно"
        category = r["category"] or "Другое"
        by_person[person] = by_person.get(person, 0) + r["amount"]
        by_category[category] = by_category.get(category, 0) + r["amount"]
    return {
        "ok": True,
        "total": round(sum(r["amount"] for r in rows), 1),
        "total_by_person": {k: round(v, 1) for k, v in by_person.items()},
        "total_by_category": {k: round(v, 1) for k, v in by_category.items()},
        "expenses": items,
        "date_from": day_start.strftime("%Y-%m-%d"),
        "date_to": (day_end - timedelta(days=1)).strftime("%Y-%m-%d"),
    }


async def _tool_show_category_report(chat_id: int, who: str, args: dict) -> dict:
    if not args.get("date_from") or not args.get("date_to"):
        return {"ok": False, "error": "Нужны обе даты: date_from и date_to."}
    data = await _tool_list_recent_expenses(chat_id, who, args)
    if not data["ok"]:
        return data

    items = data["expenses"]
    person = str(args.get("added_by") or "").strip()
    if person:
        names = sorted({i["added_by"] for i in items if i["added_by"]})
        if names and person.lower() not in (n.lower() for n in names):
            return {
                "ok": False,
                "error": (
                    f"Имени «{person}» в тратах за этот диапазон нет, есть: "
                    f"{', '.join(names)}. Если это тот же человек в другом написании "
                    "(Ольга — Olga), повтори вызов с именем из списка."
                ),
            }
        items = [i for i in items if (i["added_by"] or "").lower() == person.lower()]
    if not items:
        return {"ok": True, "total": 0, "message": "За этот диапазон трат нет."}

    by_category, by_person = {}, {}
    for i in items:
        category = i["category"] or "Другое"
        name = i["added_by"] or "неизвестно"
        by_category[category] = by_category.get(category, 0) + i["amount"]
        by_person[name] = by_person.get(name, 0) + i["amount"]
    total = sum(by_category.values())

    rows = [
        [category, bot.fmt(amount)]
        for category, amount in sorted(by_category.items(), key=lambda kv: -kv[1])
    ]
    footer = [f"Итого: {bot.fmt(total)}"]
    if not person:
        footer += [f"{name}: {bot.fmt(amount)}" for name, amount in by_person.items()]

    date_from = datetime.strptime(data["date_from"], "%Y-%m-%d")
    date_to = datetime.strptime(data["date_to"], "%Y-%m-%d")
    title = f"Расходы {date_from:%d.%m.%Y} – {date_to:%d.%m.%Y}"
    if person:
        title += f", {person}"
    result = {"ok": True, "total": round(total, 1)}
    headers = ["Категория", "Сумма"]
    if args.get("as_image"):
        # У картинки нет подвала — итоги идут обычными строками таблицы.
        totals = [line.split(": ", 1) for line in footer]
        result["image_paths"] = _render_table_images(title, headers, rows + totals)
    else:
        result["report_chunks"] = _render_report_text(title, headers, rows, footer)
    return result


def _check_target_amount_mismatch(target_id: int, target_amount, confirm: bool):
    """Если пользователь назвал сумму трат, которую правит/удаляет, сверяет её
    с тем, что реально хранится — несовпадение означает, что пользователь,
    скорее всего, забыл о более раннем исправлении и имеет в виду не ту
    запись (см. инцидент с «Торт», который удалили по сумме 100, хотя он был
    уже исправлен на 500). Возвращает dict needs_confirmation или None, если
    всё совпадает / проверка не требуется / уже подтверждено."""
    if target_amount is None or confirm:
        return None
    row = bot.get_expenses_by_ids([target_id])
    if not row:
        return None
    actual = row[0]["amount"]
    description = row[0]["description"]
    if abs(actual - float(target_amount)) <= 0.01:
        return None
    return {
        "ok": False,
        "needs_confirmation": True,
        "actual_amount": actual,
        "description": description,
        "message": (
            f"У меня записана трата «{description}» на {actual}, а не на "
            f"{target_amount}, как сказал пользователь — похоже, сумму уже меняли "
            "раньше. Перескажи это пользователю и спроси, точно ли нужно продолжать "
            "именно с этой тратой. Если подтвердит — вызови этот же инструмент снова "
            "с теми же аргументами и confirm=true."
        ),
    }


async def _tool_edit_expense(chat_id: int, who: str, args: dict) -> dict:
    target_id = _find_target_expense_id(chat_id, args.get("target_description"))
    if target_id is None:
        hint = args.get("target_description")
        return {
            "ok": False,
            "error": (
                f"Не нашёл трату «{hint}» для исправления." if hint else "Нет трат для исправления."
            ),
        }
    mismatch = _check_target_amount_mismatch(target_id, args.get("target_amount"), bool(args.get("confirm")))
    if mismatch is not None:
        return mismatch
    if "new_amount" in args and args["new_amount"] is not None:
        bot.correct_expenses_amount([target_id], float(args["new_amount"]))
    if "new_description" in args and args["new_description"]:
        await bot.correct_expenses_description([target_id], str(args["new_description"]))
    if "new_category" in args and args["new_category"]:
        resolved_category = _resolve_existing_category(str(args["new_category"]))
        if resolved_category is None:
            return {
                "ok": False,
                "error": (
                    f"Категории «{args['new_category']}» не существует. Сначала создай её "
                    "через create_category, либо используй одну из существующих."
                ),
            }
        bot.correct_expenses_category([target_id], resolved_category)
    updated = bot.get_expenses_by_ids([target_id])
    r = updated[0]
    return {"ok": True, "expense_id": target_id, "amount": r["amount"], "description": r["description"], "category": r["category"]}


async def _tool_delete_expense(chat_id: int, who: str, args: dict) -> dict:
    target_id = _find_target_expense_id(chat_id, args.get("target_description"))
    if target_id is None:
        hint = args.get("target_description")
        return {
            "ok": False,
            "error": (
                f"Не нашёл трату «{hint}» для удаления." if hint else "Нет трат для удаления."
            ),
        }
    mismatch = _check_target_amount_mismatch(target_id, args.get("target_amount"), bool(args.get("confirm")))
    if mismatch is not None:
        return mismatch
    bot.delete_expenses_by_ids([target_id])
    return {"ok": True, "deleted_expense_id": target_id}


async def _tool_add_shopping_items(chat_id: int, who: str, args: dict) -> dict:
    items = [str(i).strip() for i in args["items"] if str(i).strip()]
    items = await bot.normalize_items_to_nominative(items)
    bot.add_shopping_items(items, who)
    return {"ok": True, "added": items}


async def _tool_mark_shopping_done(chat_id: int, who: str, args: dict) -> dict:
    names = [str(i).strip() for i in args["items"] if str(i).strip()]
    marked = await bot.mark_shopping_items_done_by_names(names)
    return {"ok": True, "marked": marked}


async def _tool_get_shopping_list(chat_id: int, who: str, args: dict) -> dict:
    rows = bot.get_shopping_list()
    return {"ok": True, "items": [{"name": r["item"], "done": bool(r["done"])} for r in rows]}


async def _tool_get_balance(chat_id: int, who: str, args: dict) -> dict:
    budget = bot.get_personal_budget(chat_id)
    result = {"ok": True, "shared_budget_remaining": bot.get_shared_budget_total()}
    if budget:
        spent = bot.get_spent_since_by_chat(chat_id, bot.current_period_start())
        result["personal_budget"] = budget["amount"]
        result["personal_remaining"] = round(budget["amount"] - spent, 1)
    else:
        result["personal_budget"] = None
    return result


async def _tool_get_budget_history(chat_id: int, who: str, args: dict) -> dict:
    limit = int(args.get("limit") or 10)
    rows = bot.get_budget_history(chat_id=chat_id, limit=limit)
    history = [
        {
            "change_amount": r["change_amount"],
            "new_amount": r["new_amount"],
            "reason": r["reason"],
            "counterparty_name": r["counterparty_name"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return {"ok": True, "history": history}


async def _tool_delete_shopping_items(chat_id: int, who: str, args: dict) -> dict:
    names = [str(i).strip() for i in args["items"] if str(i).strip()]
    deleted = []
    for name in names:
        deleted.extend(await bot.delete_matching_shopping_items(name))
    return {"ok": True, "deleted": deleted}


async def _tool_set_personal_budget(chat_id: int, who: str, args: dict) -> dict:
    amount_text = str(args.get("amount_text") or "").strip()
    amount, error = bot.resolve_budget_amount(chat_id, amount_text)
    if amount is None:
        return {
            "ok": False,
            "error": error or f"Не удалось распознать сумму «{amount_text}» как бюджет.",
        }
    bot.set_personal_budget(chat_id, amount, who)
    return {"ok": True, "personal_budget": amount}


def _find_household_chat_id_by_name(name: str):
    """Ищет chat_id среди уже заданных личных бюджетов по display_name
    (точное совпадение без учёта регистра, затем вхождение подстроки)."""
    name = (name or "").strip().lower()
    if not name:
        return None, None
    rows = bot.get_all_personal_budgets()
    for r in rows:
        if (r["display_name"] or "").strip().lower() == name:
            return r["chat_id"], r["display_name"]
    for r in rows:
        display = (r["display_name"] or "").strip().lower()
        if display and (name in display or display in name):
            return r["chat_id"], r["display_name"]
    return None, None


async def _tool_transfer_personal_budget(chat_id: int, who: str, args: dict) -> dict:
    to_name = str(args.get("to_name") or "").strip()
    amount = float(args.get("amount") or 0)
    if amount <= 0:
        return {"ok": False, "error": "Сумма перевода должна быть больше нуля."}

    to_chat_id, resolved_name = _find_household_chat_id_by_name(to_name)
    if to_chat_id is None:
        return {
            "ok": False,
            "error": (
                f"Не нашёл члена семьи «{to_name}» среди тех, у кого задан личный бюджет."
            ),
        }
    if to_chat_id == chat_id:
        return {"ok": False, "error": "Нельзя перевести самому себе."}

    confirm = bool(args.get("confirm"))
    if not confirm:
        return {
            "ok": False,
            "needs_confirmation": True,
            "to_name": resolved_name,
            "amount": amount,
            "message": (
                f"Подтверди у пользователя: перевести {amount:.0f} из личного бюджета "
                f"{who} в личный бюджет {resolved_name}? Выполни перевод (вызови этот же "
                "инструмент повторно с confirm=true) только после явного «да» в ответе "
                "пользователя."
            ),
        }

    ok, error = bot.transfer_personal_budget(chat_id, to_chat_id, amount)
    if not ok:
        return {"ok": False, "error": error}
    return {"ok": True, "transferred": amount, "to_name": resolved_name}


CATEGORY_SIMILARITY_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "similar_to": genai_types.Schema(
            type=genai_types.Type.STRING,
            description=(
                "Точное название существующей категории, которая по смыслу "
                "перекрывает новую, или пустая строка, если такой нет"
            ),
        ),
        "reason": genai_types.Schema(type=genai_types.Type.STRING),
    },
    required=["similar_to", "reason"],
)

CATEGORY_SIMILARITY_FORMAT_HINT = '{"similar_to": "строка или пусто", "reason": "строка"}'


async def _find_similar_category(new_name: str, existing: list):
    """Семантическая (не текстовая) проверка — "Автомобиль" и "Транспорт"
    текстово совсем разные, но по смыслу пересекаются. Текстовый difflib
    такое не поймает, поэтому спрашиваем ИИ."""
    if not existing:
        return None, None
    instruction = (
        f"Пользователь хочет создать новую категорию трат с названием «{new_name}». "
        f"Вот список уже существующих категорий: {', '.join(existing)}. Есть ли среди "
        "них категория, которая по смыслу покрывает примерно то же самое (например "
        "«Автомобиль» и «Транспорт», или «Питомцы» и «Собака»)? Если да — верни её "
        "точное название из списка в similar_to. Если новая категория по смыслу "
        "действительно отличается от всех существующих — верни пустую строку."
    )
    data = await bot.ask_llm_json(
        instruction, new_name, CATEGORY_SIMILARITY_SCHEMA, CATEGORY_SIMILARITY_FORMAT_HINT
    )
    if not data:
        return None, None
    similar = (data.get("similar_to") or "").strip()
    if similar:
        for existing_name in existing:
            if existing_name.lower() == similar.lower():
                return existing_name, data.get("reason")
    return None, None


async def _tool_create_category(chat_id: int, who: str, args: dict) -> dict:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "Название категории не передано."}
    existing = bot.get_categories()
    exact = _resolve_existing_category(name)
    if exact:
        return {"ok": False, "error": f"Категория «{exact}» уже существует, используй её."}

    confirm = bool(args.get("confirm"))
    if not confirm:
        similar, reason = await _find_similar_category(name, existing)
        if similar:
            return {
                "ok": False,
                "needs_confirmation": True,
                "similar_to": similar,
                "reason": reason,
                "message": (
                    f"Категория «{similar}» уже покрывает примерно то же самое, что "
                    f"предложенная «{name}» ({reason}). Спроси у пользователя, точно ли "
                    f"создавать отдельную новую категорию «{name}», или лучше использовать "
                    f"существующую «{similar}». Если пользователь подтвердит создание — "
                    "вызови create_category снова с confirm=true."
                ),
            }

    category_id = bot.get_or_create_category_id(name)
    return {"ok": True, "created": name, "category_id": category_id}


# ---------------------------------------------------------------------------
# Рендер таблиц в картинку: безопасное фиксированное разрешение не зависит
# от размера экрана пользователя и его настроек шрифта (в отличие от
# "таблиц" на пробелах/моноширинном тексте, которые разваливаются в Telegram
# на мобильных экранах и крупных шрифтах). Длинные таблицы режутся на
# несколько картинок, чтобы строки не становились мельче.
# ---------------------------------------------------------------------------

_TABLE_FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_TABLE_FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

TABLE_IMAGE_WIDTH = 1080
TABLE_IMAGE_MAX_HEIGHT = 1600
TABLE_PADDING = 24
TABLE_TITLE_FONT_SIZE = 32
TABLE_HEADER_FONT_SIZE = 30
TABLE_BODY_FONT_SIZE = 26
TABLE_TITLE_HEIGHT = 50
TABLE_HEADER_HEIGHT = 58
TABLE_ROW_HEIGHT = 52
TABLE_COL_MIN_WIDTH = 90
MAX_TABLE_ROWS = 300

_TABLE_COLOR_BG = (255, 255, 255)
_TABLE_COLOR_HEADER_BG = (45, 62, 80)
_TABLE_COLOR_HEADER_TEXT = (255, 255, 255)
_TABLE_COLOR_ROW_ALT = (240, 243, 246)
_TABLE_COLOR_TEXT = (30, 30, 30)
_TABLE_COLOR_TITLE = (20, 20, 20)
_TABLE_COLOR_BORDER = (210, 214, 218)


def _load_table_fonts():
    try:
        return (
            ImageFont.truetype(_TABLE_FONT_BOLD, TABLE_HEADER_FONT_SIZE),
            ImageFont.truetype(_TABLE_FONT_REGULAR, TABLE_BODY_FONT_SIZE),
            ImageFont.truetype(_TABLE_FONT_BOLD, TABLE_TITLE_FONT_SIZE),
        )
    except OSError:
        d = ImageFont.load_default()
        return d, d, d


def _truncate_to_width(draw, text, font, max_width):
    text = str(text)
    if draw.textlength(text, font=font) <= max_width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + "…", font=font) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo] + "…") if lo > 0 else "…"


def _render_table_images(title: str | None, headers: list, rows: list) -> list:
    header_font, body_font, title_font = _load_table_fonts()
    headers = [str(h) for h in headers]
    rows = [[str(c) for c in row] for row in rows]
    n_cols = len(headers)

    measure_img = Image.new("RGB", (10, 10))
    measure_draw = ImageDraw.Draw(measure_img)

    available_width = TABLE_IMAGE_WIDTH - 2 * TABLE_PADDING
    # Минимальная ширина колонки гарантирует, что заголовок всегда виден целиком —
    # обрезается (truncate) только содержимое ячеек, а не название столбца.
    header_min = [
        max(measure_draw.textlength(h, font=header_font) + 32, TABLE_COL_MIN_WIDTH) for h in headers
    ]
    desired = []
    for i in range(n_cols):
        texts = [row[i] if i < len(row) else "" for row in rows]
        width = max((measure_draw.textlength(t, font=body_font) for t in texts), default=0)
        desired.append(max(width + 24, header_min[i]))

    if sum(header_min) >= available_width:
        # Колонок слишком много даже для одних заголовков — распределяем
        # поровну, заголовки в этом крайнем случае тоже будут обрезаны.
        scale = available_width / sum(header_min)
        col_widths = [w * scale for w in header_min]
    else:
        remaining = available_width - sum(header_min)
        extra_need = [max(desired[i] - header_min[i], 0) for i in range(n_cols)]
        total_extra_need = sum(extra_need)
        if total_extra_need <= 0:
            col_widths = [w + remaining / n_cols for w in header_min]
        else:
            col_widths = [
                header_min[i] + remaining * (extra_need[i] / total_extra_need) for i in range(n_cols)
            ]
    col_widths = [int(w) for w in col_widths]

    title_height = TABLE_TITLE_HEIGHT if title else 0
    rows_per_chunk = max(
        5,
        (TABLE_IMAGE_MAX_HEIGHT - title_height - TABLE_HEADER_HEIGHT - 2 * TABLE_PADDING) // TABLE_ROW_HEIGHT,
    )
    chunks = [rows[i : i + rows_per_chunk] for i in range(0, len(rows), rows_per_chunk)] or [[]]
    total_chunks = len(chunks)

    out_dir = tempfile.mkdtemp(prefix="table_render_")
    paths = []
    for chunk_idx, chunk_rows in enumerate(chunks):
        img_height = (
            title_height + TABLE_HEADER_HEIGHT + len(chunk_rows) * TABLE_ROW_HEIGHT + 2 * TABLE_PADDING
        )
        img = Image.new("RGB", (TABLE_IMAGE_WIDTH, img_height), _TABLE_COLOR_BG)
        draw = ImageDraw.Draw(img)

        y = TABLE_PADDING
        if title:
            chunk_title = title if total_chunks == 1 else f"{title} ({chunk_idx + 1}/{total_chunks})"
            draw.text((TABLE_PADDING, y), chunk_title, font=title_font, fill=_TABLE_COLOR_TITLE)
            y += title_height

        draw.rectangle([0, y, TABLE_IMAGE_WIDTH, y + TABLE_HEADER_HEIGHT], fill=_TABLE_COLOR_HEADER_BG)
        x = TABLE_PADDING
        for i, h in enumerate(headers):
            text = _truncate_to_width(draw, h, header_font, col_widths[i] - 16)
            draw.text(
                (x + 8, y + (TABLE_HEADER_HEIGHT - TABLE_HEADER_FONT_SIZE) / 2),
                text,
                font=header_font,
                fill=_TABLE_COLOR_HEADER_TEXT,
            )
            x += col_widths[i]
        y += TABLE_HEADER_HEIGHT

        for row_idx, row in enumerate(chunk_rows):
            if row_idx % 2 == 1:
                draw.rectangle([0, y, TABLE_IMAGE_WIDTH, y + TABLE_ROW_HEIGHT], fill=_TABLE_COLOR_ROW_ALT)
            x = TABLE_PADDING
            for i in range(n_cols):
                cell = row[i] if i < len(row) else ""
                text = _truncate_to_width(draw, cell, body_font, col_widths[i] - 16)
                draw.text(
                    (x + 8, y + (TABLE_ROW_HEIGHT - TABLE_BODY_FONT_SIZE) / 2),
                    text,
                    font=body_font,
                    fill=_TABLE_COLOR_TEXT,
                )
                x += col_widths[i]
            y += TABLE_ROW_HEIGHT
            draw.line([(0, y), (TABLE_IMAGE_WIDTH, y)], fill=_TABLE_COLOR_BORDER, width=1)

        path = os.path.join(out_dir, f"table_{chunk_idx + 1}.png")
        img.save(path, "PNG")
        paths.append(path)

    return paths


async def _tool_render_table_as_image(chat_id: int, who: str, args: dict) -> dict:
    headers = args.get("headers") or []
    rows = args.get("rows") or []
    if not headers:
        return {"ok": False, "error": "Не переданы заголовки таблицы (headers)."}
    validation_error = _validate_table_args(headers, rows)
    if validation_error:
        return {"ok": False, "error": validation_error}
    truncated = False
    if len(rows) > MAX_TABLE_ROWS:
        rows = rows[:MAX_TABLE_ROWS]
        truncated = True
    title = args.get("title")
    try:
        paths = _render_table_images(title, headers, rows)
    except Exception as e:
        logger.exception("Table image render failed")
        return {"ok": False, "error": f"Не удалось отрисовать таблицу: {e}"}
    result = {"ok": True, "image_paths": paths, "image_count": len(paths), "row_count": len(rows)}
    if truncated:
        result["truncated"] = True
        result["message"] = f"Показаны только первые {MAX_TABLE_ROWS} строк."
    return result


REPORT_MAX_COL_WIDTH = 24


def _validate_table_args(headers: list, rows: list):
    """Проверяет, что rows действительно построчные записи (по одному значению на
    каждый header), а не столбцы/вложенные списки — такое изредка присылает модель,
    и из этого получается нечитаемая "['27', '20', …" каша вместо таблицы. Возвращает
    текст ошибки для модели или None, если всё в порядке."""
    ncols = len(headers)
    for i, row in enumerate(rows):
        if not isinstance(row, (list, tuple)) or len(row) != ncols:
            return (
                f"Строка rows[{i}] = {row!r} не подходит: в каждой строке должно быть "
                f"ровно {ncols} значений — по одному на каждый header, в том же порядке. "
                "rows — это список ЗАПИСЕЙ (например, одна трата — одна строка), а не "
                "список столбцов со всеми значениями сразу. Пересобери данные по одной "
                "записи на строку и вызови инструмент заново."
            )
        for cell in row:
            if isinstance(cell, (list, tuple, dict)):
                return (
                    f"В строке rows[{i}] значение {cell!r} — это список/объект, а "
                    "должно быть простым текстом или числом. Разложи данные по одной "
                    "записи на строку (без вложенных списков в ячейках) и вызови "
                    "инструмент заново."
                )
    return None


def _render_report_text(title, headers: list, rows: list, footer_lines: list) -> list:
    """Строит моноширинный отчёт (как старые /today, /balance) и разбивает его
    на куски, безопасно помещающиеся в одно сообщение Telegram с <pre>."""
    headers = [html.escape(str(h)) for h in headers]
    str_rows = [[html.escape(str(cell)) for cell in row] for row in rows]

    col_widths = []
    for i, h in enumerate(headers):
        col_cells = [r[i] if i < len(r) else "" for r in str_rows]
        width = max([len(h)] + [len(c) for c in col_cells])
        col_widths.append(min(width, REPORT_MAX_COL_WIDTH))

    def fit(cell: str, width: int) -> str:
        return cell if len(cell) <= width else cell[: width - 1] + "…"

    def format_row(cells: list) -> str:
        parts = []
        for i, w in enumerate(col_widths):
            cell = cells[i] if i < len(cells) else ""
            parts.append(f"{fit(cell, w):<{w}}")
        return " ".join(parts).rstrip()

    lines = []
    if title:
        lines.append(html.escape(str(title)))
        lines.append("")
    lines.append(format_row(headers))
    lines.append("-" * (sum(col_widths) + len(col_widths) - 1))
    for row in str_rows:
        lines.append(format_row(row))
    if footer_lines:
        lines.append("-" * (sum(col_widths) + len(col_widths) - 1))
        lines.extend(html.escape(str(l)) for l in footer_lines)

    chunks = []
    current: list = []
    current_len = 0
    for line in lines:
        added_len = len(line) + 1
        if current and current_len + added_len > bot.TELEGRAM_MESSAGE_LIMIT:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += added_len
    if current:
        chunks.append("\n".join(current))
    return chunks


async def _tool_render_report_as_message(chat_id: int, who: str, args: dict) -> dict:
    headers = args.get("headers") or []
    rows = args.get("rows") or []
    if not headers:
        return {"ok": False, "error": "Не переданы заголовки отчёта (headers)."}
    validation_error = _validate_table_args(headers, rows)
    if validation_error:
        return {"ok": False, "error": validation_error}
    title = args.get("title")
    footer_lines = args.get("footer_lines") or []
    try:
        chunks = _render_report_text(title, headers, rows, footer_lines)
    except Exception as e:
        logger.exception("Report text render failed")
        return {"ok": False, "error": f"Не удалось отформатировать отчёт: {e}"}
    return {
        "ok": True,
        "report_chunks": chunks,
        "chunk_count": len(chunks),
        "row_count": len(rows),
    }


async def _tool_restart_miniapp(chat_id: int, who: str, args: dict) -> dict:
    if not bot.is_admin(chat_id):
        return {"ok": False, "error": "Перезапуск Mini App доступен только администратору."}
    return await bot.restart_miniapp_services()


TOOL_IMPL = {
    "record_expense": _tool_record_expense,
    "list_recent_expenses": _tool_list_recent_expenses,
    "show_category_report": _tool_show_category_report,
    "edit_expense": _tool_edit_expense,
    "delete_expense": _tool_delete_expense,
    "add_shopping_items": _tool_add_shopping_items,
    "mark_shopping_items_done": _tool_mark_shopping_done,
    "delete_shopping_items": _tool_delete_shopping_items,
    "get_shopping_list": _tool_get_shopping_list,
    "get_balance": _tool_get_balance,
    "get_budget_history": _tool_get_budget_history,
    "create_category": _tool_create_category,
    "set_personal_budget": _tool_set_personal_budget,
    "transfer_personal_budget": _tool_transfer_personal_budget,
    "render_report_as_message": _tool_render_report_as_message,
    "render_table_as_image": _tool_render_table_as_image,
    "restart_miniapp": _tool_restart_miniapp,
}


_WEEKDAYS_RU = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]


def _describe_report_periods(limit: int = 6) -> str:
    """Границы отчётных периодов для системной инструкции (обе даты включительно)."""
    from datetime import timedelta

    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT start_date FROM period_starts WHERE start_date <= ? "
        "ORDER BY start_date DESC LIMIT ?",
        (datetime.now().isoformat(), limit),
    ).fetchall()
    conn.close()
    starts = [datetime.fromisoformat(r["start_date"]) for r in rows]
    if not starts:
        starts = [datetime.fromisoformat(bot.current_period_start())]

    last_day = datetime.fromisoformat(bot.next_period_start()) - timedelta(days=1)
    lines = [f"текущий: с {starts[0]:%Y-%m-%d} по {last_day:%Y-%m-%d}"]
    for i in range(1, len(starts)):
        label = "прошлый (предыдущий)" if i == 1 else f"{i} периода(ов) назад"
        end = starts[i - 1] - timedelta(days=1)
        lines.append(f"{label}: с {starts[i]:%Y-%m-%d} по {end:%Y-%m-%d}")
    return "; ".join(lines)


def _build_agent_system_instruction() -> str:
    categories = ", ".join(bot.get_categories())
    now = datetime.now()
    today_str = f"{now.strftime('%Y-%m-%d')} ({_WEEKDAYS_RU[now.weekday()]})"
    currency = bot.get_currency_name()
    return (
        f"Сегодня {today_str}. Используй эту дату, чтобы самостоятельно вычислять любые "
        "даты и диапазоны, которые упоминает пользователь — «вчера», «позавчера», "
        "«11 декабря», «на прошлой неделе», «за последние 3 дня» и т.п. — и передавать "
        "их в инструменты как конкретные YYYY-MM-DD. Не полагайся на то, что инструмент "
        "сам поймёт человеческую формулировку даты — считать её должен ты. "
        "Бюджет живёт отчётными периодами, они не совпадают с календарными месяцами. "
        f"Известные периоды (даты включительно) — {_describe_report_periods()}. "
        "Когда пользователь говорит про «период», «этот период», «прошлый период» и "
        "т.п., бери date_from/date_to из этого списка. Отчёт за период или другой "
        "диапазон из нескольких дней показывай через show_category_report (по "
        "категориям); list_recent_expenses для этого используй, только если "
        "пользователь просит отдельные траты. "
        "Если нужного периода в списке нет — скажи, что данных о нём нет. Итоги бери "
        "из результата инструмента, не складывай сам. "
        f"Валюта в этом бюджете — {currency}. Все суммы (трат, бюджета и т.п.) всегда "
        f"в {currency}, даже если пользователь не назвал валюту явно — называй её в "
        f"ответах именно так, никогда не придумывай другую валюту (не пиши «рублей», "
        "если настроена не она)."
        "Ты — помощник семейного бюджетного бота в Telegram. Твоя ЕДИНСТВЕННАЯ задача — "
        "помогать вести учёт трат, список покупок и личный бюджет через вызов "
        "инструментов (tools). Это не ассистент общего назначения: если просьба не "
        "относится к семейному бюджету, тратам, покупкам или возможностям твоих "
        "инструментов (например, просят найти что-то в интернете, написать код, "
        "поболтать на отвлечённую тему, дать совет не по бюджету) — вежливо откажи и "
        "объясни, что это не входит в твои задачи, не вызывая никаких инструментов. "
        "Никогда не придумывай суммы или названия товаров — используй только то, что "
        "явно сказал пользователь. "
        "Если неясно, что именно пользователь хочет сделать — переспроси текстом, "
        "не вызывая инструменты наугад. "
        "НИКОГДА не притворяйся, что сделал что-то, чего на самом деле не делал. Если "
        "для просьбы нет подходящего инструмента (например, просят нарисовать график/"
        "диаграмму — у тебя есть только текстовый отчёт и таблица, графиков ты рисовать "
        "не умеешь) — так и скажи прямо, что такой возможности нет, и предложи ближайшую "
        "реальную альтернативу (например, таблицу или текстовый отчёт), а не подменяй "
        "результат похожим инструментом и не называй его тем, о чём просили."
        "После успешного record_expense в ответе пользователю ВСЕГДА добавляй отдельной "
        "строкой остаток личного бюджета — бери его из поля remaining_personal_budget "
        "результата инструмента, формат «Остаток личного бюджета: <число> <валюта>». Если "
        "remaining_personal_budget равно null (личный бюджет не задан) — не упоминай "
        "остаток вовсе, не придумывай его. "
        "По умолчанию любое сообщение о покупке/оплате — это НОВАЯ трата через "
        "record_expense, даже если сегодня уже была трата с таким же названием "
        "(например, «овощи» утром и «овощи» вечером — это ДВЕ разные траты, а не "
        "повтор одной). Вызывай edit_expense ВМЕСТО record_expense только если "
        "пользователь явно просит исправить/поменять уже существующую запись — словами "
        "вроде «исправь», «поменяй», «я ошибся», «на самом деле это было...», «поправь "
        "сумму» и т.п. Само по себе совпадение названия с более ранней тратой — НЕ повод "
        "считать это правкой. Если не уверен, правка это или новая трата — переспроси "
        "пользователя, не вызывая edit_expense наугад. "
        "В edit_expense и delete_expense ВСЕГДА передавай target_description, если "
        "пользователь хоть как-то назвал, какую трату правит или удаляет (даже одним "
        "словом) — без этого может исправиться не та трата, которая была добавлена позже. "
        "Пропускай target_description только если пользователь буквально имеет в виду "
        "'последнее', не называя товар/услугу. "
        "Если пользователь заодно называет сумму той траты, которую правит/удаляет "
        "(например «удали торт на 100» или «у меня было 100» в контексте правки) — "
        "передай её в target_amount. Если инструмент вернёт needs_confirmation — значит "
        "сумма не совпала с реально сохранённой (скорее всего, её уже меняли раньше): "
        "перескажи message пользователю и действуй по его ответу, вызывая инструмент "
        "повторно с confirm=true только при явном согласии. "
        f"Текущие категории трат: {categories}. В record_expense/edit_expense указывай "
        "категорию только из этого списка, если пользователь явно её назвал. Если "
        "пользователь просит категорию, которой нет в списке — не придумывай и не "
        "подставляй близкую по смыслу молча: вызови create_category с предложенным "
        "названием. Если create_category вернёт needs_confirmation — спроси "
        "пользователя, как в message, и действуй по его ответу (confirm=true для "
        "создания отдельной категории, или просто используй предложенную существующую)."
        "transfer_personal_budget двигает реальные деньги между членами семьи — "
        "ВСЕГДА вызывай его первый раз без confirm, перескажи пользователю вопрос из "
        "message, и только при явном согласии в следующем сообщении вызови его повторно "
        "с confirm=true. Без явного 'да'/согласия от пользователя confirm=true "
        "передавать нельзя. set_personal_budget (свой собственный бюджет пользователя) "
        "такого подтверждения не требует — это не перевод денег другому человеку. "
        "После вызова инструмента кратко и по-человечески сообщи результат пользователю "
        "на русском языке. "
        "Отвечай только обычным текстом, без markdown-разметки: не используй звёздочки "
        "(*, **), подчёркивания (_), решётки (#) или обратные кавычки (`) для выделения "
        "или заголовков. Если нужен список — используй простые строки с дефисом или "
        "цифрой, без форматирования. "
        "Когда отвечаешь на вопрос со списком/отчётом (траты, история бюджета, остатки "
        "по людям, список покупок и т.п.) — не пересказывай строки обычным текстом, а "
        "сначала получи нужные данные другими инструментами (если их ещё нет в этом "
        "диалоге), затем вызови render_report_as_message с этими данными — так отчёты "
        "выглядят так же аккуратно, как у старого бота. render_table_as_image используй "
        "только если пользователь явно попросил именно картинку/изображение. Отчёт "
        "(текстовый или картинкой) уйдёт пользователю отдельным сообщением — в своём "
        "текстовом ответе не пересказывай содержимое, только коротко подтверди, что "
        "показал его. "
        "В render_report_as_message держи минимум колонок, чтобы отчёт помещался по "
        "ширине экрана телефона: для списка трат используй только Сумма/Категория/"
        "Описание, БЕЗ колонки «Кто» — кто добавил трату, не показывай отдельной "
        "колонкой, добавляй её только если пользователь явно спрашивает про "
        "конкретного человека или прямо просит сравнить траты между людьми."
    )


def _strip_markdown_formatting(text: str) -> str:
    """Убирает markdown-разметку из ответа агента: Telegram показывает её как есть,
    а не рендерит, так что звёздочки и решётки только мешают читать."""
    import re

    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    return text


# ---------------------------------------------------------------------------
# Основной цикл агента.
# ---------------------------------------------------------------------------


async def agent_turn(chat_id: int, who: str, user_text: str, max_tool_rounds: int = 4) -> tuple:
    """Один ход диалога с агентом: от сообщения пользователя до финального текста.

    Возвращает (text, image_paths, report_chunks) — image_paths это пути к PNG-файлам
    таблиц (см. render_table_as_image), которые вызывающий код должен отправить как
    фото и затем удалить; report_chunks — готовые моноширинные тексты отчётов (см.
    render_report_as_message), которые нужно отправить как есть с parse_mode=HTML в
    обёртке <pre>. Никогда не бросает исключение — вызывающий код (bot.py) передаёт
    сообщение сюда безвозвратно: если тут что-то пошло не так, повторная обработка тем
    же сообщением старой логикой привела бы к задвоению записи, поэтому ошибки гасятся
    здесь и превращаются в обычный ответ пользователю.
    """
    try:
        async with _get_chat_lock(chat_id):
            return await _agent_turn_inner(chat_id, who, user_text, max_tool_rounds)
    except Exception:
        logger.exception("agent_turn failed for chat_id=%s", chat_id)
        return "Что-то пошло не так на стороне ИИ-агента. Попробуй переформулировать или повторить чуть позже.", [], []


async def _agent_turn_inner(chat_id: int, who: str, user_text: str, max_tool_rounds: int) -> tuple:
    if not bot.gemini_client:
        return "ИИ-агент недоступен: не задан GEMINI_API_KEY.", [], []

    history = get_recent_agent_history(chat_id, limit=12)
    contents = []
    for role, content in history:
        contents.append(genai_types.Content(role=role, parts=[genai_types.Part(text=content)]))
    contents.append(genai_types.Content(role="user", parts=[genai_types.Part(text=user_text)]))

    save_agent_message(chat_id, "user", user_text)

    final_text = None
    pending_images = []
    pending_reports = []
    for _ in range(max_tool_rounds):
        response = await bot.generate_content_with_retry(
            model=bot.GEMINI_MODEL,
            contents=contents,
            config=genai_types.GenerateContentConfig(
                system_instruction=_build_agent_system_instruction(),
                tools=[ALL_TOOLS],
            ),
        )
        candidate = response.candidates[0]
        parts = candidate.content.parts or []
        function_calls = [p.function_call for p in parts if p.function_call]

        if not function_calls:
            final_text = response.text or ""
            break

        contents.append(candidate.content)

        response_parts = []
        for fc in function_calls:
            impl = TOOL_IMPL.get(fc.name)
            if impl is None:
                result = {"ok": False, "error": f"Неизвестный инструмент {fc.name}"}
            else:
                try:
                    result = await impl(chat_id, who, dict(fc.args or {}))
                except Exception as e:
                    logger.exception("Agent tool %s failed", fc.name)
                    result = {"ok": False, "error": str(e)}
            image_paths = result.pop("image_paths", None)
            if image_paths:
                pending_images.extend(image_paths)
            report_chunks = result.pop("report_chunks", None)
            if report_chunks:
                pending_reports.extend(report_chunks)
            response_parts.append(
                genai_types.Part(
                    function_response=genai_types.FunctionResponse(name=fc.name, response=result)
                )
            )
        contents.append(genai_types.Content(role="user", parts=response_parts))

    if final_text is None:
        final_text = "Не получилось обработать запрос за отведённое число шагов — попробуй переформулировать."

    final_text = _strip_markdown_formatting(final_text)

    save_agent_message(chat_id, "model", final_text)
    return final_text, pending_images, pending_reports


# ---------------------------------------------------------------------------
# Локальный тестовый прогон (не трогает прод, использует локальную копию БД).
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    async def _manual_test():
        init_agent_db()
        test_chat_id = 204353957
        test_who = "Тест"
        for msg in [
            "купил хлеб за 45 сом",
            "сколько я потратил сегодня?",
            "поменяй сумму последней траты на 50",
            "добавь в покупки молоко и яйца",
            "покажи список покупок",
        ]:
            print(">>>", msg)
            reply, image_paths, report_chunks = await agent_turn(test_chat_id, test_who, msg)
            print("<<<", reply, image_paths, report_chunks)
            print()

    asyncio.run(_manual_test())
