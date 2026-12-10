"""
Этап 1-2 плана превращения бота в агента: описание инструментов (tools) и
цикл agent_turn() с function calling через Gemini.

Этот модуль НЕ подключён к bot.py и не вызывается в проде — это отдельный,
тестируемый локально контур. Подключение произойдёт отдельным шагом, под
feature-флагом, только после того, как это будет проверено и одобрено.
"""

import asyncio
import json
import logging
from datetime import datetime

from google.genai import types as genai_types

import bot

logger = logging.getLogger(__name__)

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
    description="Показать последние траты пользователя за сегодня или за указанное число дней.",
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "days": genai_types.Schema(
                type=genai_types.Type.INTEGER,
                description="За сколько последних дней показать траты (по умолчанию 1 — сегодня)",
            ),
        },
    ),
)

TOOL_EDIT_EXPENSE = genai_types.FunctionDeclaration(
    name="edit_expense",
    description=(
        "Исправить одну трату пользователя: сумму, название или категорию. "
        "Передавай только то поле, которое нужно поменять. ВАЖНО: если пользователь "
        "назвал словами, какую трату правит (например «исправь госпошлину» или "
        "«поправь сумму за хлеб»), обязательно передай это название в target_description "
        "— иначе может по ошибке исправиться более поздняя трата, а не та, что названа. "
        "target_description не передавай только если пользователь явно имеет в виду "
        "самую последнюю добавленную трату, не называя её."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "target_description": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Название/описание той траты, которую правим, если пользователь его назвал",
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
        },
    ),
)

TOOL_DELETE_LAST_EXPENSE = genai_types.FunctionDeclaration(
    name="delete_expense",
    description=(
        "Удалить одну трату пользователя. ВАЖНО: если пользователь назвал, какую "
        "трату удалить, передай её название в target_description — иначе может "
        "удалиться не та (более поздняя) трата."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "target_description": genai_types.Schema(
                type=genai_types.Type.STRING,
                description="Название/описание той траты, которую удаляем, если пользователь его назвал",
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

ALL_TOOLS = genai_types.Tool(
    function_declarations=[
        TOOL_RECORD_EXPENSE,
        TOOL_LIST_RECENT_EXPENSES,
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
        remaining = budget["amount"] - spent
    return {
        "ok": True,
        "expense_id": expense_id,
        "amount": amount,
        "description": description,
        "category": category,
        "remaining_personal_budget": remaining,
    }


def _get_last_expense_id(chat_id: int):
    conn = bot.get_conn()
    row = conn.execute(
        "SELECT id FROM expenses WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    conn.close()
    return row["id"] if row else None


def _find_target_expense_id(chat_id: int, target_description: str):
    """Ищет трату по названию среди последних записей чата (сначала точное
    вхождение подстроки, затем нечёткое совпадение через difflib). Если
    target_description не передан — откатывается на последнюю добавленную
    трату (старое поведение, годится только когда пользователь явно не
    называл, какую трату имеет в виду)."""
    target_description = (target_description or "").strip()
    if not target_description:
        return _get_last_expense_id(chat_id)

    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT id, description FROM expenses WHERE chat_id = ? ORDER BY id DESC LIMIT 30",
        (chat_id,),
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
    days = int(args.get("days") or 1)
    from datetime import timedelta

    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = bot.get_conn()
    rows = conn.execute(
        "SELECT e.id, e.amount, e.description, c.name AS category "
        "FROM expenses e LEFT JOIN categories c ON e.category_id = c.id "
        "WHERE e.chat_id = ? AND e.created_at >= ? ORDER BY e.id",
        (chat_id, since),
    ).fetchall()
    conn.close()
    items = [
        {"id": r["id"], "amount": r["amount"], "description": r["description"], "category": r["category"]}
        for r in rows
    ]
    return {"ok": True, "expenses": items}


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
        result["personal_remaining"] = budget["amount"] - spent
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


TOOL_IMPL = {
    "record_expense": _tool_record_expense,
    "list_recent_expenses": _tool_list_recent_expenses,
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
}


def _build_agent_system_instruction() -> str:
    categories = ", ".join(bot.get_categories())
    return (
        "Ты — помощник семейного бюджетного бота в Telegram. Твоя задача — помогать "
        "вести учёт трат, список покупок и личный бюджет через вызов инструментов (tools). "
        "Никогда не придумывай суммы или названия товаров — используй только то, что "
        "явно сказал пользователь. Если сообщение не связано с тратами, покупками или "
        "бюджетом — ответь обычным текстом без вызова инструментов. "
        "Если неясно, что именно пользователь хочет сделать — переспроси текстом, "
        "не вызывая инструменты наугад. "
        "В edit_expense и delete_expense ВСЕГДА передавай target_description, если "
        "пользователь хоть как-то назвал, какую трату правит или удаляет (даже одним "
        "словом) — без этого может исправиться не та трата, которая была добавлена позже. "
        "Пропускай target_description только если пользователь буквально имеет в виду "
        "'последнее', не называя товар/услугу. "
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
        "цифрой, без форматирования."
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


async def agent_turn(chat_id: int, who: str, user_text: str, max_tool_rounds: int = 4) -> str:
    """Один ход диалога с агентом: от сообщения пользователя до финального текста.

    Всегда возвращает текст, никогда не бросает исключение — вызывающий код
    (bot.py) передаёт сообщение сюда безвозвратно: если тут что-то пошло не
    так, повторная обработка тем же сообщением старой логикой привела бы к
    задвоению записи, поэтому ошибки гасятся здесь и превращаются в обычный
    ответ пользователю.
    """
    try:
        return await _agent_turn_inner(chat_id, who, user_text, max_tool_rounds)
    except Exception:
        logger.exception("agent_turn failed for chat_id=%s", chat_id)
        return "Что-то пошло не так на стороне ИИ-агента. Попробуй переформулировать или повторить чуть позже."


async def _agent_turn_inner(chat_id: int, who: str, user_text: str, max_tool_rounds: int) -> str:
    if not bot.gemini_client:
        return "ИИ-агент недоступен: не задан GEMINI_API_KEY."

    history = get_recent_agent_history(chat_id, limit=12)
    contents = []
    for role, content in history:
        contents.append(genai_types.Content(role=role, parts=[genai_types.Part(text=content)]))
    contents.append(genai_types.Content(role="user", parts=[genai_types.Part(text=user_text)]))

    save_agent_message(chat_id, "user", user_text)

    final_text = None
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
    return final_text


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
            reply = await agent_turn(test_chat_id, test_who, msg)
            print("<<<", reply)
            print()

    asyncio.run(_manual_test())
