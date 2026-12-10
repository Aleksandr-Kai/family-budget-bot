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
                description="Категория (если пользователь явно её назвал), иначе не передавай поле",
                enum=bot.CATEGORIES,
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
    name="edit_last_expense",
    description=(
        "Исправить последнюю добавленную трату пользователя: сумму, название или категорию. "
        "Передавай только то поле, которое нужно поменять."
    ),
    parameters=genai_types.Schema(
        type=genai_types.Type.OBJECT,
        properties={
            "new_amount": genai_types.Schema(type=genai_types.Type.NUMBER),
            "new_description": genai_types.Schema(type=genai_types.Type.STRING),
            "new_category": genai_types.Schema(type=genai_types.Type.STRING, enum=bot.CATEGORIES),
        },
    ),
)

TOOL_DELETE_LAST_EXPENSE = genai_types.FunctionDeclaration(
    name="delete_last_expense",
    description="Удалить последнюю добавленную трату пользователя.",
    parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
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

ALL_TOOLS = genai_types.Tool(
    function_declarations=[
        TOOL_RECORD_EXPENSE,
        TOOL_LIST_RECENT_EXPENSES,
        TOOL_EDIT_EXPENSE,
        TOOL_DELETE_LAST_EXPENSE,
        TOOL_ADD_SHOPPING_ITEMS,
        TOOL_MARK_SHOPPING_DONE,
        TOOL_GET_SHOPPING_LIST,
        TOOL_GET_BALANCE,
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
    category = args.get("category") or await bot.determine_category(description)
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


async def _tool_edit_last_expense(chat_id: int, who: str, args: dict) -> dict:
    last_id = _get_last_expense_id(chat_id)
    if last_id is None:
        return {"ok": False, "error": "Нет трат для исправления."}
    if "new_amount" in args and args["new_amount"] is not None:
        bot.correct_expenses_amount([last_id], float(args["new_amount"]))
    if "new_description" in args and args["new_description"]:
        await bot.correct_expenses_description([last_id], str(args["new_description"]))
    if "new_category" in args and args["new_category"]:
        bot.correct_expenses_category([last_id], str(args["new_category"]))
    updated = bot.get_expenses_by_ids([last_id])
    r = updated[0]
    return {"ok": True, "expense_id": last_id, "amount": r["amount"], "description": r["description"], "category": r["category"]}


async def _tool_delete_last_expense(chat_id: int, who: str, args: dict) -> dict:
    rows = bot.get_expenses(since=bot.current_period_start())
    mine = [r for r in rows if r["chat_id"] == chat_id] if rows else []
    if not mine:
        return {"ok": False, "error": "Нет трат для удаления в этом периоде."}
    last_id = mine[-1]["id"]
    bot.delete_expenses_by_ids([last_id])
    return {"ok": True, "deleted_expense_id": last_id}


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


TOOL_IMPL = {
    "record_expense": _tool_record_expense,
    "list_recent_expenses": _tool_list_recent_expenses,
    "edit_last_expense": _tool_edit_last_expense,
    "delete_last_expense": _tool_delete_last_expense,
    "add_shopping_items": _tool_add_shopping_items,
    "mark_shopping_items_done": _tool_mark_shopping_done,
    "get_shopping_list": _tool_get_shopping_list,
    "get_balance": _tool_get_balance,
}


AGENT_SYSTEM_INSTRUCTION = (
    "Ты — помощник семейного бюджетного бота в Telegram. Твоя задача — помогать "
    "вести учёт трат, список покупок и личный бюджет через вызов инструментов (tools). "
    "Никогда не придумывай суммы или названия товаров — используй только то, что "
    "явно сказал пользователь. Если сообщение не связано с тратами, покупками или "
    "бюджетом — ответь обычным текстом без вызова инструментов. "
    "Если неясно, что именно пользователь хочет сделать — переспроси текстом, "
    "не вызывая инструменты наугад. "
    "После вызова инструмента кратко и по-человечески сообщи результат пользователю "
    "на русском языке."
)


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
                system_instruction=AGENT_SYSTEM_INSTRUCTION,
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
