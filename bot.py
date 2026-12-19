import asyncio
import calendar
import contextvars
import difflib
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonDefault,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH") or os.path.join(BASE_DIR, "money_control.db")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = "gemini-3.5-flash-lite"
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# DeepSeek — запасной (или, если задано в .env, основной) провайдер для
# текстовых ИИ-задач (разбор трат, категории, сверка списка покупок и
# т.п.). Голос и фото распознаёт только Gemini — у DeepSeek нет мультимодальных
# моделей, поэтому transcribe_voice_with_gemini/parse_image_with_gemini
# всегда идут напрямую в Gemini, без выбора провайдера.
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

# Какой провайдер пробовать первым для текстовых задач: "gemini" (по
# умолчанию) или "deepseek". Второй, если для него задан ключ, используется
# как запасной — автоматически, без дополнительной настройки.
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").strip().lower()

# ИИ-агент (agent_core.py, function calling вместо жёстких regex-команд) —
# выключен по умолчанию, включается через .env:
#   AGENT_MODE_ENABLED=1
#   AGENT_MODE_CHAT_IDS=204353957,5247323435   (пусто — значит для ВСЕХ чатов)
# Старая (regex) логика при этом никуда не девается и продолжает работать
# самостоятельно как запасной путь: если try_handle_with_agent() вернула
# False (агент выключен — флагом, рантайм-кнопкой или списком chat_id),
# сообщение обрабатывается ровно как раньше.
AGENT_MODE_ENABLED = os.getenv("AGENT_MODE_ENABLED", "0").strip() == "1"
AGENT_MODE_CHAT_IDS = {
    int(x) for x in os.getenv("AGENT_MODE_CHAT_IDS", "").split(",") if x.strip().lstrip("-").isdigit()
}

# Пауз между повторными попытками при перегрузке Gemini (503) — сама
# перегрузка почти всегда временная (со стороны Google), поэтому вместо
# немедленного отказа ждём и пробуем снова, пока не кончатся попытки.
GEMINI_RETRY_DELAYS = [5, 15, 30, 60, 60]

# Устанавливается в main() после создания Application — нужен, чтобы
# отправить уведомление о повторных попытках из generate_content_with_retry,
# куда chat_id/context не прокидываются explicitно (см. current_chat_id).
telegram_bot = None

# ContextVar вместо явного параметра — так все вложенные Gemini-вызовы внутри
# обработки одного сообщения (парсинг, категория, сверка списка покупок и
# т.д.) знают, кому писать, без изменения сигнатур всех промежуточных
# функций. Выставляется в начале handle_text/handle_photo/handle_voice.
current_chat_id: contextvars.ContextVar = contextvars.ContextVar(
    "current_chat_id", default=None
)

_last_retry_notice: dict = {}
RETRY_NOTICE_DEBOUNCE_SECONDS = 20

# Пока не ноль — Gemini упёрся в лимит запросов (HTTP 429, RESOURCE_EXHAUSTED)
# и все вызовы должны сразу отказывать без похода в сеть, до этого момента
# (time.monotonic()). Лимит минутный (free tier), поэтому отдельно от 503 —
# здесь нет смысла повторять попытку раньше, чем Google сам разрешит.
_llm_cooldown_until = 0.0


class LLMRateLimited(Exception):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"Gemini: превышен лимit запросов, повтор через {retry_after:.0f}с")


def _extract_retry_delay(details) -> float:
    """Достаёт retryDelay (в секундах) из тела ошибки 429, если Google его
    прислал; иначе разумное значение по умолчанию."""
    try:
        for d in details.get("error", {}).get("details", []):
            if d.get("@type", "").endswith("RetryInfo"):
                delay = d.get("retryDelay", "")
                if delay.endswith("s"):
                    return float(delay[:-1])
    except Exception:
        pass
    return 60.0


async def _notify_rate_limited(retry_after: float):
    chat_id = current_chat_id.get()
    if chat_id is None or telegram_bot is None:
        return
    now = time.monotonic()
    if now - _last_retry_notice.get(chat_id, 0) < RETRY_NOTICE_DEBOUNCE_SECONDS:
        return
    _last_retry_notice[chat_id] = now
    try:
        await telegram_bot.send_message(
            chat_id,
            f"🚦 Gemini достиг лимита запросов в минуту. Подожду {int(retry_after) + 1}с, "
            "пока лимит сбросится — до этого момента ИИ-распознавание временно недоступно, "
            "попробуйте отправить сообщение ещё раз чуть позже.",
        )
    except Exception:
        logger.exception("Не удалось отправить уведомление о лимите Gemini")


async def _notify_retry_in_progress():
    """Сообщает пользователю, что запрос не потерян — просто Gemini сейчас
    недоступен и бот пробует снова. С debounce, чтобы при нескольких
    параллельных Gemini-вызовах (например, категории для нескольких позиций
    чека) не прислать несколько одинаковых уведомлений подряд."""
    chat_id = current_chat_id.get()
    if chat_id is None or telegram_bot is None:
        return
    now = time.monotonic()
    if now - _last_retry_notice.get(chat_id, 0) < RETRY_NOTICE_DEBOUNCE_SECONDS:
        return
    _last_retry_notice[chat_id] = now
    try:
        await telegram_bot.send_message(
            chat_id,
            "⏳ Gemini сейчас перегружен и не отвечает. Запрос не потерян — "
            "пробую ещё раз, сообщу, как только обработается.",
        )
    except Exception:
        logger.exception("Не удалось отправить уведомление о повторной попытке")


async def generate_content_with_retry(**kwargs):
    """Обёртка над gemini_client.aio.models.generate_content.

    При HTTP 503 (модель перегружена) — повторяет попытку с паузами.
    При HTTP 429 (лимит запросов исчерпан) — не повторяет вообще: включает
    общий кулдаун на указанное Google время, и все вызовы (в том числе из
    других обработчиков) до его истечения сразу отказывают без обращения к
    сети. Любая другая ошибка пробрасывается сразу."""
    global _llm_cooldown_until
    now = time.monotonic()
    if now < _llm_cooldown_until:
        remaining = _llm_cooldown_until - now
        await _notify_rate_limited(remaining)
        raise LLMRateLimited(remaining)

    delays = [0] + GEMINI_RETRY_DELAYS
    for i, delay in enumerate(delays):
        if delay:
            logger.warning("Gemini вернул 503, повтор через %sс (попытка %s/%s)", delay, i + 1, len(delays))
            await _notify_retry_in_progress()
            await asyncio.sleep(delay)
        try:
            return await gemini_client.aio.models.generate_content(**kwargs)
        except genai_errors.ClientError as e:
            if e.code != 429:
                raise
            retry_after = _extract_retry_delay(e.details)
            _llm_cooldown_until = time.monotonic() + retry_after
            logger.warning("Gemini: лимит запросов исчерпан, кулдаун на %.0fс", retry_after)
            await _notify_rate_limited(retry_after)
            raise LLMRateLimited(retry_after)
        except genai_errors.ServerError as e:
            if e.code != 503 or i == len(delays) - 1:
                raise
            continue


async def _call_gemini_json(system_instruction: str, user_content: str, schema):
    """Текстовый запрос к Gemini со структурированным JSON-ответом по
    заданной схеме. None — провайдер недоступен (нет ключа) или любая
    ошибка вызова (включая кулдаун/лимит — уже залогированы внутри
    generate_content_with_retry)."""
    if not gemini_client:
        return None
    try:
        response = await generate_content_with_retry(
            model=GEMINI_MODEL,
            contents=user_content,
            config=genai_types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json",
                response_schema=schema,
            ),
        )
        return json.loads(response.text)
    except Exception:
        logger.exception("Ошибка обращения к Gemini API")
        return None


async def _call_deepseek_json(system_instruction: str, user_content: str):
    """Текстовый запрос к DeepSeek (OpenAI-совместимый chat/completions) с
    режимом гарантированного JSON-ответа. В отличие от Gemini, DeepSeek не
    умеет принудительно следовать схеме — формат описывается текстом в
    system_instruction. None — нет ключа или любая ошибка (сеть, невалидный
    JSON и т.п.)."""
    if not DEEPSEEK_API_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                DEEPSEEK_URL,
                headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
                json={
                    "model": DEEPSEEK_MODEL,
                    "messages": [
                        {"role": "system", "content": system_instruction},
                        {"role": "user", "content": user_content},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0,
                },
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            return json.loads(content)
    except Exception:
        logger.exception("Ошибка обращения к DeepSeek API")
        return None


async def ask_llm_json(system_instruction: str, user_content: str, gemini_schema, deepseek_format_hint: str):
    """Текстовая ИИ-задача с основным и запасным провайдером.

    Пробует LLM_PROVIDER первым, затем — второго (если для него настроен
    ключ). Возвращает разобранный JSON (dict) от того, кто первым ответил
    успешно, или None, если недоступны оба (вызывающий код в этом случае
    ведёт себя так, будто ИИ вообще нет — как было до DeepSeek)."""
    deepseek_instruction = (
        f"{system_instruction}\n\nОтветь строго в виде JSON: {deepseek_format_hint}"
    )
    callers = {
        "gemini": lambda: _call_gemini_json(system_instruction, user_content, gemini_schema),
        "deepseek": lambda: _call_deepseek_json(deepseek_instruction, user_content),
    }
    order = [LLM_PROVIDER] + [p for p in callers if p != LLM_PROVIDER]
    for provider in order:
        result = await callers[provider]()
        if result is not None:
            return result
    return None

ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID")) if os.getenv("ADMIN_CHAT_ID") else None

# Временный адрес туннеля для экспериментального HTML-отчёта (Mini App).
# Меняется при перезапуске cloudflared — тогда нужно обновить .env.
EXPERIMENTAL_REPORT_URL = os.getenv("EXPERIMENTAL_REPORT_URL")
# Mini App (webapp_server.py) — отдельный туннель, отдельная переменная.
EXPERIMENTAL_MINIAPP_URL = os.getenv("EXPERIMENTAL_MINIAPP_URL")

CANCEL_TEXT = "Отмена"
CANCEL_KEYBOARD = ReplyKeyboardMarkup(
    [[CANCEL_TEXT]], resize_keyboard=True, one_time_keyboard=True
)

# Главное меню — постоянная клавиатура вместо списка слэш-команд. Показана
# после /start и восстанавливается после временных клавиатур (отмена ввода
# бюджета и т.п.), чтобы не пропадала.
MENU_TODAY = "📅 Расходы сегодня"
MENU_SUMMARY = "📋 Расходы по дням"
MENU_CATEGORIES = "📊 Итоги по категориям"
MENU_SHOPPING = "🛒 Список покупок"
MENU_BUDGET = "💰 Бюджет"
MENU_SET_BUDGET = "✏️ Задать личный бюджет"
MENU_COMMANDS = "📜 Команды"


def _last_menu_row(chat_id: int) -> list:
    # Пока у чата ещё нет личного бюджета — показываем кнопку его задать,
    # после этого на её месте показываем "Команды", сам ввод остаётся
    # доступен через /mybudget.
    if get_personal_budget(chat_id):
        return [MENU_BUDGET, MENU_COMMANDS]
    return [MENU_BUDGET, MENU_SET_BUDGET]


def _main_menu_keyboard(chat_id: int) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [MENU_TODAY, MENU_SUMMARY],
            [MENU_CATEGORIES, MENU_SHOPPING],
            _last_menu_row(chat_id),
        ],
        resize_keyboard=True,
        # Без этого Telegram прячет кастомную клавиатуру, как только у
        # пользователя открывается обычная клавиатура телефона (например, для
        # голосового ввода) — отсюда ощущение, что меню "постоянно пропадает".
        is_persistent=True,
    )


# Переключатель: клавиатура с быстрыми командами временно отключена (переходим
# на ИИ-агента с обычным текстом), но код не удалён — верни True, чтобы вернуть
# её обратно.
SHOW_MENU_KEYBOARD = True


def menu_keyboard(chat_id: int):
    """Разметка клавиатуры для reply_markup: обычное меню, если оно включено
    (SHOW_MENU_KEYBOARD), иначе явный ReplyKeyboardRemove(), чтобы убрать с
    экрана уже показанную ранее клавиатуру."""
    return _main_menu_keyboard(chat_id) if SHOW_MENU_KEYBOARD else ReplyKeyboardRemove()


# Кнопка "Убрать выполненное" — инлайн-кнопка под списком покупок (не
# ломает главное меню-клавиатуру), появляется только если есть вычёркнутые
# пункты.
REMOVE_DONE_CALLBACK = "shopping_clear_done"
REMOVE_DONE_BUTTON_TEXT = "🧹 Убрать выполненное"

MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]

MONTHS_NOM = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# "2х500 связь" / "2x500 связь" / "2*20 вода" -> количество x цена за штуку, описание
MULT_RE = re.compile(r"^(\d+)\s*[xх×*]\s*(\d+(?:[.,]\d+)?)\s+(.+)$", re.IGNORECASE)
# "40 вода" -> сумма, описание
SIMPLE_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s+(.+)$")
# описание вида "... по 55" или заканчивающееся числом — похоже на "количество
# по цене за штуку" в свободной форме ("3 кг огурцов по 55"), а не на простую
# "сумма + описание". В таких случаях лучше не угадывать, а отдать Gemini.
AMBIGUOUS_RE = re.compile(r"\bпо\s+\d+(?:[.,]\d+)?\b|\d+(?:[.,]\d+)?\s*$", re.IGNORECASE)


def parse_expense_line(line: str):
    line = line.strip()
    if not line:
        return None

    m = MULT_RE.match(line)
    if m:
        qty = int(m.group(1))
        unit_price = float(m.group(2).replace(",", "."))
        description = m.group(3).strip()
        amount = qty * unit_price
        display_desc = f"{description} ({qty}×{unit_price:g})"
        return amount, display_desc

    m = SIMPLE_RE.match(line)
    if m:
        description = m.group(2).strip()
        if AMBIGUOUS_RE.search(description):
            return None
        amount = float(m.group(1).replace(",", "."))
        return amount, description

    return None


EXPENSE_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "expenses": genai_types.Schema(
            type=genai_types.Type.ARRAY,
            items=genai_types.Schema(
                type=genai_types.Type.OBJECT,
                properties={
                    "amount": genai_types.Schema(
                        type=genai_types.Type.NUMBER,
                        description="Сумма траты в сомах",
                    ),
                    "description": genai_types.Schema(
                        type=genai_types.Type.STRING,
                        description="Краткое описание траты (1-4 слова)",
                    ),
                },
                required=["amount", "description"],
            ),
        )
    },
    required=["expenses"],
)

GEMINI_SYSTEM_INSTRUCTION = (
    "Ты распознаёшь траты в свободном тексте на русском языке для бота учёта "
    "расходов. Извлеки все траты (сумма в сомах и краткое описание, 1-4 слова) "
    "из сообщения пользователя. Если явных сумм денег в тексте нет, верни "
    "пустой список expenses."
)


def _extract_expenses_from_json(data: dict):
    result = []
    for e in data.get("expenses", []):
        try:
            amount = float(e["amount"])
            description = str(e["description"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if amount > 0 and description:
            result.append((amount, description))
    return result


EXPENSE_FORMAT_HINT = '{"expenses": [{"amount": число, "description": "строка"}]}'


async def parse_with_gemini(text: str):
    """Пытается распознать траты в сложном свободном тексте через ИИ
    (основной и запасной провайдер, см. LLM_PROVIDER/DEEPSEEK_API_KEY).

    Возвращает список (amount, description) или None, если оба провайдера
    недоступны (нет ключей, ошибка API и т.п.) — тогда вызывающий код
    должен вести себя так, будто ИИ-интеграции нет.
    """
    data = await ask_llm_json(GEMINI_SYSTEM_INSTRUCTION, text, EXPENSE_SCHEMA, EXPENSE_FORMAT_HINT)
    if data is None:
        return None
    return _extract_expenses_from_json(data)


GEMINI_IMAGE_SYSTEM_INSTRUCTION = (
    "Тебе присылают фотографию или скриншот, полученные ботом учёта расходов. "
    "Это НЕ обязательно чек — это может быть скриншот перевода или платежа, "
    "банковское уведомление, страница интернет-магазина с заказом, а может "
    "быть вообще не связано с тратами (случайное фото, документ, мем, "
    "скриншот переписки и т.п.) — не считай заранее, что на изображении есть "
    "покупка. Извлеки траты (сумма в сомах и краткое описание, 1-4 слова) "
    "только если на изображении ЯВНО видна конкретная сумма и что она "
    "означает. Если это чек с несколькими позициями — верни каждую позицию "
    "отдельной тратой. Если явных трат нет или изображение не про расходы — "
    "верни пустой список expenses, ничего не придумывай."
)


async def parse_image_with_gemini(image_bytes: bytes, mime_type: str = "image/jpeg"):
    """Пытается распознать траты на изображении (чек, скриншот платежа и т.п.)
    через Gemini. Возвращает список (amount, description), пустой список,
    если трат не найдено, или None при ошибке вызова."""
    if not gemini_client:
        return None
    try:
        image_part = genai_types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        response = await generate_content_with_retry(
            model=GEMINI_MODEL,
            contents=[image_part],
            config=genai_types.GenerateContentConfig(
                system_instruction=GEMINI_IMAGE_SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                response_schema=EXPENSE_SCHEMA,
            ),
        )
        return _extract_expenses_from_json(json.loads(response.text))
    except Exception:
        logger.exception("Ошибка обращения к Gemini API (изображение)")
        return None


GEMINI_TRANSCRIBE_INSTRUCTION = (
    "Расшифруй голосовое сообщение дословно на русском языке (если сказано на "
    "другом языке — расшифруй на нём же). Верни только текст расшифровки, без "
    "комментариев, кавычек и пояснений."
)


async def transcribe_voice_with_gemini(audio_bytes: bytes, mime_type: str = "audio/ogg"):
    """Расшифровывает голосовое сообщение в текст через Gemini. Возвращает
    строку с текстом, пустую строку, если ничего не расслышано, или None при
    ошибке вызова."""
    if not gemini_client:
        return None
    try:
        audio_part = genai_types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        response = await generate_content_with_retry(
            model=GEMINI_MODEL,
            contents=[audio_part],
            config=genai_types.GenerateContentConfig(
                system_instruction=GEMINI_TRANSCRIBE_INSTRUCTION,
            ),
        )
        return (response.text or "").strip()
    except Exception:
        logger.exception("Ошибка обращения к Gemini API (расшифровка голосового)")
        return None


CATEGORIES = ["Продукты", "Кафе", "Транспорт", "Дом", "Здоровье", "Личное", "Собака", "Связь", "Другое"]

# Порядок важен: более специфичные категории проверяются раньше общей
# "Продукты", иначе случайное совпадение подстроки (например, "рис" внутри
# "Рисовый сендвич") перетягивает результат не туда.
CATEGORY_KEYWORDS = {
    "Связь": [
        "связь", "интернет", "мобильн", "тариф", "мегаком", "o!", "beeline",
        "билайн",
    ],
    "Кафе": [
        "латте", "кафе", "столовая", "ресторан", "сендвич",
        "пирожн", "тарталетк", "капучино", "обед", "ужин", "завтрак",
        "щербет",
    ],
    "Транспорт": [
        "такси", "тулпар", "яндекс", "проезд", "автобус", "метро",
        "бензин", "заправк",
    ],
    "Дом": [
        "домофон", "мышеловк", "файл-карман", "канцеляр", "ремонт",
        "сантех", "лампочк", "батарейк", "бытхим", "хозтовар",
    ],
    "Здоровье": [
        "стрепсилс", "аптек", "лекарств", "витамин", "таблетк", "врач",
        "больниц",
    ],
    "Личное": [
        "стрижк", "маникюр", "экран", "следочк", "одежд", "обувь", "космет",
    ],
    "Собака": [
        "требух", "собак", "корм для собак", "поводок", "ошейник",
    ],
    "Продукты": [
        "хлеб", "вода", "молоко", "яйц", "сыр", "колбас", "огурц", "помидор",
        "лук", "перец", "лепёшк", "лепешк", "фасол", "тыкв",
        "мандарин", "лимон", "банан", "крыль", "ножк", "грудк", "кабачк",
        "морковк", "форель", "овощ", "водка", "пиво", "вино", "печень",
        "пакет", "конфет", "круп", "мясо", "рис", "сахар", "соль", "масло",
        "яблок", "виноград", "творог", "сметан", "йогурт",
        "жвачк", "картошк", "картофел", "кофе", "булочк",
    ],
}


def guess_category_locally(description: str):
    text = description.lower()
    for category, keywords in CATEGORY_KEYWORDS.items():
        if any(kw in text for kw in keywords):
            return category
    return None


# Дополнение к CATEGORY_KEYWORDS: там хранятся обрезанные "корни" слов для
# поиска подстрокой (например "круп", а не "крупа") — для сверки на похожесть
# нужны полные слова, иначе "группа" сравнивается с обрубком "круп", а не с
# "крупа", и сходство недооценивается.
CANONICAL_ITEM_WORDS = frozenset([
    "крупа", "хлеб", "вода", "молоко", "яйца", "сыр", "колбаса", "огурцы",
    "помидоры", "лук", "перец", "лепёшка", "лепешка", "фасоль", "тыква",
    "мандарины", "лимон", "бананы", "крылья", "ножки", "грудка", "кабачки",
    "морковка", "форель", "овощи", "водка", "пиво", "вино", "печень",
    "пакеты", "конфеты", "мясо", "рис", "сахар", "соль", "масло", "яблоки",
    "виноград", "творог", "сметана", "йогурт", "жвачка", "картошка",
    "картофель", "булочка", "бытхимия", "хозтовары", "домофон", "мышеловка",
    "канцелярия", "ремонт", "сантехника", "лампочка", "батарейки", "кофе",
    "латте", "кафе", "столовая", "ресторан", "сендвич", "пирожное",
    "тарталетка", "капучино", "обед", "ужин", "завтрак", "щербет", "такси",
    "проезд", "автобус", "метро", "бензин", "заправка", "аптека",
    "лекарства", "витамины", "таблетки", "стрижка", "маникюр", "одежда",
    "обувь", "косметика", "требуха", "собака", "корм", "поводок",
    "ошейник", "связь", "интернет", "тариф",
])


def get_known_description_words() -> frozenset:
    """Самообучающийся словарь правдоподобных слов для трат: канонические
    слова из категорий + реально использовавшиеся раньше описания трат.
    Используется не как запрет, а как подсказка/автокоррекция для типичных
    искажений голосового распознавания."""
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT description FROM expenses").fetchall()
    conn.close()
    words = set(CANONICAL_ITEM_WORDS)
    for r in rows:
        for w in re.findall(r"[а-яёa-z]+", r["description"].lower()):
            if len(w) >= 3:
                words.add(w)
    return frozenset(words)


def correct_suspicious_word(word: str):
    """Проверяет одно слово (без уточняющего слова рядом) на похожесть на
    словарь уже встречавшихся трат. Возвращает (слово, статус):
    статус True — слово заменено на похожее из словаря (вероятное искажение
    голосового распознавания, например "группа" -> "крупа"); статус False —
    слово и так знакомое, менять не нужно; статус None — слово незнакомое и
    ни на что похожее не найдено (ничего не выдумываем, но предупреждаем)."""
    vocab = get_known_description_words()
    lw = word.lower()
    if lw in vocab:
        return word, False
    matches = difflib.get_close_matches(lw, vocab, n=1, cutoff=0.72)
    if matches:
        return matches[0], True
    return word, None


def review_single_word_description(description: str):
    """Для описаний без уточняющего слова (ровно одно слово) проверяет его
    по словарю и, если похоже на искажение распознавания, исправляет —
    "в покупках не может быть «группы» без уточнения" и т.п. Возвращает
    (итоговое_описание, заметка_для_пользователя_или_None)."""
    words = description.split()
    if len(words) != 1:
        return description, None
    original = words[0]
    corrected, status = correct_suspicious_word(original)
    if status is True:
        return corrected, f"«{original}» распознано как «{corrected}»"
    if status is None:
        return description, f"не уверен(а) в слове «{original}», проверьте"
    return description, None


CATEGORY_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "category": genai_types.Schema(type=genai_types.Type.STRING, enum=CATEGORIES),
    },
    required=["category"],
)

CATEGORY_SYSTEM_INSTRUCTION = (
    "Определи наиболее подходящую категорию расхода по его краткому описанию. "
    f"Выбери ровно одну категорию из списка: {', '.join(CATEGORIES)}. "
    "Если ничего явно не подходит, выбери 'Другое'."
)


CATEGORY_FORMAT_HINT = '{"category": "ровно одна из: ' + ", ".join(CATEGORIES) + '"}'


async def classify_category_with_gemini(description: str) -> str:
    data = await ask_llm_json(CATEGORY_SYSTEM_INSTRUCTION, description, CATEGORY_SCHEMA, CATEGORY_FORMAT_HINT)
    if data is None:
        return "Другое"
    category = data.get("category")
    return category if category in CATEGORIES else "Другое"


async def determine_category(description: str) -> str:
    """Определяет категорию расхода: сначала локально по ключевым словам,
    затем по кэшу уже спрошенных у Gemini описаний, и только если ничего не
    подошло — обращается к Gemini (и сохраняет ответ в кэш)."""
    local = guess_category_locally(description)
    if local:
        return local

    cached = get_cached_category(description)
    if cached:
        return cached

    category = await classify_category_with_gemini(description)
    cache_category(description, category)
    return category


SHOPPING_MATCH_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "matched_numbers": genai_types.Schema(
            type=genai_types.Type.ARRAY,
            items=genai_types.Schema(type=genai_types.Type.INTEGER),
        ),
    },
    required=["matched_numbers"],
)

SHOPPING_MATCH_INSTRUCTION = (
    "Тебе дан пронумерованный список запланированных покупок и текст (описание "
    "траты или сообщение о выполнении). Определи, какие пункты списка "
    "соответствуют тому же товару, что назван в тексте — учитывай падежи, "
    "синонимы, опечатки и расхождения при расшифровке голоса (одно и то же "
    "может быть написано по-разному, например 'билевую верёвку' и 'бельевая "
    "верёвка' — это один и тот же товар). Верни номера подходящих пунктов "
    "(matched_numbers). Если совпадений нет — верни пустой список."
)


SHOPPING_MATCH_FORMAT_HINT = '{"matched_numbers": [число, ...]}'


async def match_shopping_items_with_gemini(text: str, items: list) -> list:
    """items — список (id, название). Возвращает id пунктов, которые ИИ
    посчитал соответствующими тексту."""
    if not items:
        return []
    numbered = "\n".join(f"{i + 1}. {name}" for i, (_, name) in enumerate(items))
    prompt = f"Список покупок:\n{numbered}\n\nТекст: {text}"
    data = await ask_llm_json(
        SHOPPING_MATCH_INSTRUCTION, prompt, SHOPPING_MATCH_SCHEMA, SHOPPING_MATCH_FORMAT_HINT
    )
    if data is None:
        return []
    numbers = data.get("matched_numbers", [])
    matched_ids = []
    for n in numbers:
        try:
            pos = int(n) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= pos < len(items):
            matched_ids.append(items[pos][0])
    return matched_ids


# Быстрый локальный путь для самых очевидных случаев — чтобы не дёргать
# Gemini на каждое "удали из списка выполненные".
DELETE_ALL_DONE_WORDS = {
    "выполненные", "выполненное", "выполненный", "выполненных", "выполнено",
}

DELETE_ALL_DONE_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "is_all_done": genai_types.Schema(type=genai_types.Type.BOOLEAN),
    },
    required=["is_all_done"],
)

DELETE_ALL_DONE_INSTRUCTION = (
    "Пользователь пишет боту учёта покупок фразу после слов 'удали из "
    "списка'. Определи: это просьба удалить ЦЕЛИКОМ все уже "
    "купленные/выполненные пункты списка (например 'выполненные', "
    "'купленное', 'купленные вещи', 'то что уже купили', 'готовое') — тогда "
    "is_all_done = true. Если названы конкретные товары для удаления "
    "(например 'молоко и хлеб') — is_all_done = false."
)


DELETE_ALL_DONE_FORMAT_HINT = '{"is_all_done": true/false}'


async def is_delete_all_done_request(text: str) -> bool:
    normalized = text.strip(" .").lower()
    if normalized in DELETE_ALL_DONE_WORDS:
        return True
    data = await ask_llm_json(
        DELETE_ALL_DONE_INSTRUCTION, text, DELETE_ALL_DONE_SCHEMA, DELETE_ALL_DONE_FORMAT_HINT
    )
    if data is None:
        return False
    return bool(data.get("is_all_done", False))


NOMINATIVE_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "items": genai_types.Schema(
            type=genai_types.Type.ARRAY,
            items=genai_types.Schema(type=genai_types.Type.STRING),
        ),
    },
    required=["items"],
)

NOMINATIVE_INSTRUCTION = (
    "Тебе дан пронумерованный список названий товаров для покупки на русском "
    "языке — они могли попасть в любом падеже (например, после слова "
    "'купить'). Приведи каждое название к именительному падежу (словарной "
    "форме), сохрани порядок и ровно то же количество пунктов. Не меняй "
    "смысл, не переводи, не добавляй и не убирай пункты — только падеж/форму."
)


NOMINATIVE_FORMAT_HINT = '{"items": ["строка", ...]} — ровно столько же пунктов, в том же порядке'


async def normalize_items_to_nominative(items: list) -> list:
    """Приводит названия пунктов списка покупок к именительному падежу через
    ИИ. При недоступности обоих провайдеров или несовпадении количества
    элементов возвращает исходный список без изменений."""
    if not items:
        return items
    prompt = "\n".join(f"{i + 1}. {it}" for i, it in enumerate(items))
    data = await ask_llm_json(NOMINATIVE_INSTRUCTION, prompt, NOMINATIVE_SCHEMA, NOMINATIVE_FORMAT_HINT)
    if data is None:
        return items
    normalized = data.get("items", [])
    if len(normalized) == len(items):
        return [(n or "").strip() or orig for n, orig in zip(normalized, items)]
    return items


# Фразы-триггеры (BUY_PREFIX_RE/DONE_LIST_PREFIX_RE/DELETE_PREFIX_RE,
# определены ниже) ловят только фиксированный порядок слов ("удали из
# списка сыр"). Пользователь может сказать иначе ("удали сыр из списка
# покупок") — ту же команду, но в свободном порядке. Если сообщение
# содержит явный намёк на список покупок (корень "списк", "куплен",
# "купил", "выполнен"), но не совпало ни с одним жёстким шаблоном —
# спрашиваем ИИ, что имелось в виду, вместо того чтобы требовать от
# пользователя запоминать точную формулировку.
SHOPPING_INTENT_HINT_RE = re.compile(r"спис[оа]?к|куплен|купил|выполнен", re.IGNORECASE)

SHOPPING_INTENT_SCHEMA = genai_types.Schema(
    type=genai_types.Type.OBJECT,
    properties={
        "intent": genai_types.Schema(
            type=genai_types.Type.STRING,
            enum=["add", "done", "delete", "delete_all_done", "none"],
        ),
        "items": genai_types.Schema(
            type=genai_types.Type.ARRAY, items=genai_types.Schema(type=genai_types.Type.STRING)
        ),
    },
    required=["intent", "items"],
)

SHOPPING_INTENT_INSTRUCTION = (
    "Пользователь пишет боту учёта расходов и списка покупок сообщение, которое "
    "может (а может и не) быть командой по списку покупок — в любом порядке слов "
    "и свободной формулировке, не только стандартными фразами. Определи intent:\n"
    "- 'add' — добавить пункт(ы) в список покупок (например 'купить хлеб', "
    "'добавь в список молоко', 'нужно ещё взять сыр')\n"
    "- 'done' — отметить пункт(ы) как выполненные/купленные, не удаляя из списка "
    "(например 'выполнено молоко', 'хлеб куплен', 'я купила сыр')\n"
    "- 'delete' — удалить конкретные пункт(ы) из списка, независимо от порядка слов "
    "(например 'удали сыр из списка покупок', 'убери из списка хлеб', "
    "'сыр больше не нужен в списке')\n"
    "- 'delete_all_done' — удалить ВСЕ уже выполненные пункты целиком (например "
    "'удали из списка всё выполненное', 'убери купленное из списка')\n"
    "- 'none' — сообщение вообще не про список покупок (например обычная трата "
    "вроде '150 хлеб', или не относится к списку покупок)\n"
    "В items верни названия товаров, упомянутых в сообщении (пустой список для "
    "'delete_all_done' и 'none')."
)

SHOPPING_INTENT_FORMAT_HINT = '{"intent": "add|done|delete|delete_all_done|none", "items": ["строка", ...]}'


async def classify_shopping_intent(text: str):
    """Если сообщение похоже на команду по списку покупок (есть характерный
    корень), но не совпало с жёсткими фразами-триггерами — спрашивает ИИ,
    что имелось в виду. Возвращает dict {"intent": ..., "items": [...]}
    или None, если явно не похоже на команду по списку / ИИ недоступен."""
    if not SHOPPING_INTENT_HINT_RE.search(text):
        return None
    data = await ask_llm_json(
        SHOPPING_INTENT_INSTRUCTION, text, SHOPPING_INTENT_SCHEMA, SHOPPING_INTENT_FORMAT_HINT
    )
    if not data or data.get("intent") not in ("add", "done", "delete", "delete_all_done"):
        return None
    return data


def fmt(amount: float) -> str:
    return str(round(amount))


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS budget (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            amount REAL NOT NULL,
            start_date TEXT NOT NULL,
            set_by TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            added_by TEXT,
            amount REAL NOT NULL,
            description TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS access_requests (
            chat_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            username TEXT,
            full_name TEXT,
            requested_at TEXT NOT NULL,
            decided_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS personal_budget (
            chat_id INTEGER PRIMARY KEY,
            amount REAL NOT NULL,
            start_date TEXT NOT NULL,
            display_name TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            day INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS currency_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            base TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS bot_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            admin_chat_id INTEGER,
            invite_code TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            shared_budget_total REAL NOT NULL,
            shared_spent REAL NOT NULL,
            shared_remaining REAL NOT NULL,
            details TEXT NOT NULL,
            logged_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_watch_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            logged_start TEXT,
            warned_start TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        )"""
    )
    for name in CATEGORIES:
        conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))

    conn.execute(
        """CREATE TABLE IF NOT EXISTS budget_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            display_name TEXT,
            change_amount REAL NOT NULL,
            new_amount REAL NOT NULL,
            reason TEXT NOT NULL,
            counterparty_chat_id INTEGER,
            counterparty_name TEXT,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS agent_runtime_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL
        )"""
    )

    conn.execute(
        """CREATE TABLE IF NOT EXISTS category_cache (
            description TEXT PRIMARY KEY,
            category_id INTEGER NOT NULL REFERENCES categories(id)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS shopping_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item TEXT NOT NULL,
            done INTEGER NOT NULL DEFAULT 0,
            added_by TEXT,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS expense_message_map (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            expense_ids TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        )"""
    )

    # Миграция со старой схемы (отдельный бюджет/траты на каждый chat_id)
    # на общий семейный бюджет и общую историю трат.
    tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "budgets" in tables:
        row = conn.execute(
            "SELECT amount, start_date FROM budgets ORDER BY start_date DESC LIMIT 1"
        ).fetchone()
        if row and not conn.execute("SELECT 1 FROM budget WHERE id = 1").fetchone():
            conn.execute(
                "INSERT INTO budget (id, amount, start_date, set_by) VALUES (1, ?, ?, NULL)",
                (row["amount"], row["start_date"]),
            )
        conn.execute("DROP TABLE budgets")

    conn.execute(
        """CREATE TABLE IF NOT EXISTS period_starts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_date TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        )"""
    )

    expense_cols = {r["name"] for r in conn.execute("PRAGMA table_info(expenses)")}
    if "added_by" not in expense_cols:
        conn.execute("ALTER TABLE expenses ADD COLUMN added_by TEXT")

    if "category_id" not in expense_cols:
        conn.execute("ALTER TABLE expenses ADD COLUMN category_id INTEGER REFERENCES categories(id)")
        if "category" in expense_cols:
            # Миграция со старой схемы, где категория хранилась текстом прямо
            # в expenses, на нормализованную category_id.
            for row in conn.execute(
                "SELECT DISTINCT category FROM expenses WHERE category IS NOT NULL"
            ):
                conn.execute(
                    "INSERT OR IGNORE INTO categories (name) VALUES (?)", (row["category"],)
                )
            conn.execute(
                """UPDATE expenses SET category_id = (
                       SELECT id FROM categories WHERE categories.name = expenses.category
                   )
                   WHERE category IS NOT NULL"""
            )
            conn.execute("ALTER TABLE expenses DROP COLUMN category")

    cache_cols = {r["name"] for r in conn.execute("PRAGMA table_info(category_cache)")}
    if "category" in cache_cols and "category_id" not in cache_cols:
        conn.execute("ALTER TABLE category_cache ADD COLUMN category_id INTEGER REFERENCES categories(id)")
        for row in conn.execute("SELECT DISTINCT category FROM category_cache"):
            conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (row["category"],))
        conn.execute(
            """UPDATE category_cache SET category_id = (
                   SELECT id FROM categories WHERE categories.name = category_cache.category
               )"""
        )
        conn.execute("ALTER TABLE category_cache DROP COLUMN category")

    conn.commit()
    conn.close()


def get_access_status(chat_id: int):
    conn = get_conn()
    row = conn.execute(
        "SELECT status FROM access_requests WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    conn.close()
    return row["status"] if row else None


def grant_access_via_invite(chat_id: int, username: str, full_name: str):
    """Доступ по приглашению — сразу approved, без ожидания админа."""
    conn = get_conn()
    now = datetime.now().isoformat()
    conn.execute(
        """INSERT INTO access_requests (chat_id, status, username, full_name, requested_at, decided_at)
           VALUES (?, 'approved', ?, ?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET
               status='approved', username=excluded.username,
               full_name=excluded.full_name, decided_at=excluded.decided_at""",
        (chat_id, username, full_name, now, now),
    )
    conn.commit()
    conn.close()


def list_approved_members():
    conn = get_conn()
    rows = conn.execute(
        "SELECT chat_id, username, full_name FROM access_requests "
        "WHERE status = 'approved' ORDER BY decided_at"
    ).fetchall()
    conn.close()
    return rows


def revoke_access(chat_id: int) -> bool:
    """Отзывает доступ приглашённого участника — удаляет его запись, как
    будто он никогда не переходил по ссылке, и его личный бюджет (он больше
    не часть семьи, его лимит не должен входить в общую сумму и попадаться в
    /allbudgets). Траты, которые он уже добавил, не трогаем — это общая
    история семейного бюджета (см. CLAUDE.md). Чтобы попасть в бота снова,
    понадобится новая ссылка-приглашение."""
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM access_requests WHERE chat_id = ? AND status = 'approved'",
        (chat_id,),
    )
    conn.execute("DELETE FROM personal_budget WHERE chat_id = ?", (chat_id,))
    conn.commit()
    removed = cur.rowcount > 0
    conn.close()
    return removed


def get_broadcast_chat_ids() -> list:
    """Все чаты, которым можно писать рассылкой: одобренные пользователи
    плюс администратор (у него доступ не через access_requests)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT chat_id FROM access_requests WHERE status = 'approved'"
    ).fetchall()
    conn.close()
    chat_ids = {r["chat_id"] for r in rows}
    if ADMIN_CHAT_ID is not None:
        chat_ids.add(ADMIN_CHAT_ID)
    return list(chat_ids)


async def broadcast_message(text: str, reply_markup=None, parse_mode=None):
    if telegram_bot is None:
        return
    for chat_id in get_broadcast_chat_ids():
        try:
            await telegram_bot.send_message(
                chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode
            )
        except Exception:
            logger.exception("Не удалось отправить рассылку в чат %s", chat_id)


async def notify_chat(chat_id: int, text: str):
    if telegram_bot is None:
        return
    try:
        await telegram_bot.send_message(chat_id, text)
    except Exception:
        logger.exception("Не удалось отправить уведомление в чат %s", chat_id)


async def notify_if_shopping_list_cleared():
    """Если список покупок только что полностью опустел — сообщает об этом
    всем рассылкой. Кнопка "Список покупок" теперь часть главного меню и
    всегда на месте, её не трогаем."""
    if shopping_list_is_empty():
        await broadcast_message("✅ Список покупок пуст.")


def get_period_day() -> int:
    conn = get_conn()
    row = conn.execute("SELECT day FROM period_settings WHERE id = 1").fetchone()
    conn.close()
    return row["day"] if row else 1


def set_period_day(day: int):
    conn = get_conn()
    conn.execute(
        """INSERT INTO period_settings (id, day) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET day=excluded.day""",
        (day,),
    )
    conn.commit()
    conn.close()


def get_base_currency() -> str:
    """Валюта, в которой суммы показываются по умолчанию в мини-аппе. Все
    траты при этом по-прежнему хранятся и вводятся в сомах (KGS) — это
    только настройка отображения, конвертация считается на лету."""
    conn = get_conn()
    row = conn.execute("SELECT base FROM currency_settings WHERE id = 1").fetchone()
    conn.close()
    return row["base"] if row else "KGS"


CURRENCY_NAMES = {"KGS": "сом", "RUB": "рублей", "USD": "долларов"}


def get_currency_name() -> str:
    """Человекочитаемое название настроенной валюты для текстовых ответов —
    например, для ИИ-агента, чтобы он не выдумывал валюту сам (см. get_base_currency())."""
    code = get_base_currency()
    return CURRENCY_NAMES.get(code, code)


def set_base_currency(code: str):
    conn = get_conn()
    conn.execute(
        """INSERT INTO currency_settings (id, base) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET base=excluded.base""",
        (code,),
    )
    conn.commit()
    conn.close()


def _natural_period_start(now: datetime = None) -> str:
    """Дата начала периода по формуле "день месяца", без учёта ручной
    поправки (override)."""
    day = get_period_day()
    now = now or datetime.now()

    def clamp_day(year: int, month: int) -> int:
        return min(day, calendar.monthrange(year, month)[1])

    candidate = now.replace(day=clamp_day(now.year, now.month), hour=0, minute=0, second=0, microsecond=0)
    if candidate > now:
        month = now.month - 1 or 12
        year = now.year - 1 if now.month == 1 else now.year
        candidate = datetime(year, month, clamp_day(year, month))
    return candidate.isoformat()


def register_period_start(start_date: str):
    """Фиксирует фактическую дату начала отчётного периода в реестре.

    Это авторитетный источник границы периода — в отличие от формулы
    "день месяца", она не меняет задним числом смысл уже идущего периода,
    если позже поменять настройку дня. Можно регистрировать дату и
    заранее (например, следующую границу), она просто не будет действовать,
    пока не наступит."""
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO period_starts (start_date, created_at) VALUES (?, ?)",
        (start_date, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()
    logger.info("Зарегистрировано начало отчётного периода: %s", start_date)


def get_latest_period_start():
    conn = get_conn()
    row = conn.execute(
        "SELECT start_date FROM period_starts WHERE start_date <= ? ORDER BY start_date DESC LIMIT 1",
        (datetime.now().isoformat(),),
    ).fetchone()
    conn.close()
    return row["start_date"] if row else None


def get_next_registered_period_start():
    conn = get_conn()
    row = conn.execute(
        "SELECT start_date FROM period_starts WHERE start_date > ? ORDER BY start_date ASC LIMIT 1",
        (datetime.now().isoformat(),),
    ).fetchone()
    conn.close()
    return row["start_date"] if row else None


def current_period_start() -> str:
    """Дата начала текущего отчётного периода — берётся из реестра
    зарегистрированных начал (авторитетный источник). Формула "день
    месяца" используется только как запасной вариант для самого первого
    запуска, пока в реестре ещё ничего нет."""
    latest = get_latest_period_start()
    return latest if latest else _natural_period_start()


def next_period_start() -> str:
    """Дата начала СЛЕДУЮЩЕГО отчётного периода. Если она уже явно
    зарегистрирована заранее — берём её; иначе прикидываем по формуле
    "день месяца" от текущей границы (1-е число следующего месяца и т.п.)."""
    registered = get_next_registered_period_start()
    if registered:
        return registered
    day = get_period_day()
    cur = datetime.fromisoformat(current_period_start())
    month = cur.month + 1 if cur.month < 12 else 1
    year = cur.year + 1 if cur.month == 12 else cur.year
    clamp = min(day, calendar.monthrange(year, month)[1])
    return datetime(year, month, clamp).isoformat()


def get_period_watch_state():
    conn = get_conn()
    row = conn.execute(
        "SELECT logged_start, warned_start FROM period_watch_state WHERE id = 1"
    ).fetchone()
    conn.close()
    if not row:
        return {"logged_start": None, "warned_start": None}
    return {"logged_start": row["logged_start"], "warned_start": row["warned_start"]}


def set_period_watch_state(logged_start: str, warned_start: str):
    conn = get_conn()
    conn.execute(
        """INSERT INTO period_watch_state (id, logged_start, warned_start)
           VALUES (1, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               logged_start=excluded.logged_start, warned_start=excluded.warned_start""",
        (logged_start, warned_start),
    )
    conn.commit()
    conn.close()


def log_period_close(period_start: str, period_end: str):
    """Фиксирует в period_history итоговое состояние отчётного периода,
    который только что закончился (от period_start до period_end,
    не включительно)."""
    shared_total = get_shared_budget_total()
    shared_spent = get_spent_since(period_start, period_end)
    per_person = []
    for r in get_all_personal_budgets():
        spent = get_spent_since_by_chat(r["chat_id"], period_start, period_end)
        per_person.append(
            {
                "display_name": r["display_name"] or str(r["chat_id"]),
                "budget": r["amount"],
                "spent": spent,
                "remaining": r["amount"] - spent,
            }
        )
    details = json.dumps(per_person, ensure_ascii=False)
    conn = get_conn()
    conn.execute(
        """INSERT INTO period_history
               (period_start, period_end, shared_budget_total, shared_spent,
                shared_remaining, details, logged_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            period_start,
            period_end,
            shared_total,
            shared_spent,
            shared_total - shared_spent,
            details,
            datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    logger.info(
        "Закрыт отчётный период %s — %s: бюджет=%s, потрачено=%s, остаток=%s, по людям=%s",
        period_start[:10],
        period_end[:10],
        shared_total,
        shared_spent,
        shared_total - shared_spent,
        per_person,
    )
    return {
        "shared_total": shared_total,
        "shared_spent": shared_spent,
        "shared_remaining": shared_total - shared_spent,
        "per_person": per_person,
    }


async def notify_period_started(closed_summary: dict, new_period_start: str):
    date_label = datetime.fromisoformat(new_period_start).strftime("%d.%m.%Y")
    lines = [f"🆕 Начался новый отчётный период (с {date_label})."]
    lines.append(
        f"\nИтоги прошлого периода — общий остаток: "
        f"{closed_summary['shared_remaining']:g} сом."
    )
    for p in closed_summary["per_person"]:
        lines.append(f"— {p['display_name']}: остаток был {p['remaining']:g} сом")
    lines.append(
        "\nЛичные бюджеты обнулены — задайте свой остаток заново "
        "(/mybudget или в мини-аппе), иначе любая трата сразу уйдёт в минус."
    )
    await broadcast_message("\n".join(lines))


def reset_all_personal_budgets():
    """Обнуляет личные бюджеты всех — вызывается при старте нового отчётного
    периода: каждый должен заново указать свой реальный остаток на начало
    периода, а не наследовать цифру из прошлого периода."""
    previous_rows = get_all_personal_budgets()
    conn = get_conn()
    conn.execute("UPDATE personal_budget SET amount = 0")
    conn.commit()
    conn.close()
    for r in previous_rows:
        if r["amount"]:
            log_budget_change(r["chat_id"], r["display_name"], -r["amount"], 0.0, "period_reset")
    logger.info("Личные бюджеты обнулены в начале нового отчётного периода")


async def warn_period_ending(next_start: str, days_left: int):
    date_label = datetime.fromisoformat(next_start).strftime("%d.%m")
    period_start = current_period_start()
    lines = [f"⏳ Через {days_left} дн. ({date_label}) начнётся новый отчётный период."]
    shared_total = get_shared_budget_total()
    shared_spent = get_spent_since(period_start)
    lines.append(f"Общий остаток сейчас: {shared_total - shared_spent:g} сом.")
    for r in get_all_personal_budgets():
        spent = get_spent_since_by_chat(r["chat_id"], period_start)
        name = r["display_name"] or str(r["chat_id"])
        lines.append(f"— {name}: остаток {r['amount'] - spent:g} сом")
    lines.append(
        "\nВ новом периоде личные бюджеты будут нулевыми, пока вы заново "
        "не зададите свой остаток (/mybudget или в мини-аппе) — без этого "
        "любая трата сразу уйдёт в минус."
    )
    await broadcast_message("\n".join(lines))


async def check_period_transition():
    """Вызывается периодически: фиксирует закрытие прошедшего периода в
    лог, обнуляет личные бюджеты для нового периода и один раз
    предупреждает о скором начале нового."""
    state = get_period_watch_state()
    period_start = current_period_start()
    nxt = next_period_start()
    days_left = (datetime.fromisoformat(nxt) - datetime.now()).total_seconds() / 86400

    if state["logged_start"] != period_start:
        if state["logged_start"] is not None:
            closed_summary = log_period_close(state["logged_start"], period_start)
            reset_all_personal_budgets()
            await notify_period_started(closed_summary, period_start)
            # Сразу регистрируем следующую границу (1-е число следующего
            # месяца), чтобы цепочка периодов продолжалась автоматически,
            # без ручного вмешательства каждый месяц.
            day = get_period_day()
            cur = datetime.fromisoformat(period_start)
            month = cur.month + 1 if cur.month < 12 else 1
            year = cur.year + 1 if cur.month == 12 else cur.year
            clamp = min(day, calendar.monthrange(year, month)[1])
            register_period_start(datetime(year, month, clamp).isoformat())
        set_period_watch_state(period_start, None)
        state = {"logged_start": period_start, "warned_start": None}

    if state["warned_start"] != period_start and 0 <= days_left <= 3:
        await warn_period_ending(nxt, max(1, round(days_left)))
        set_period_watch_state(period_start, period_start)


async def period_watcher_loop():
    while True:
        try:
            await check_period_transition()
        except Exception:
            logger.exception("Ошибка в period_watcher_loop")
        await asyncio.sleep(6 * 3600)


def log_budget_change(
    chat_id: int,
    display_name_: str,
    change_amount: float,
    new_amount: float,
    reason: str,
    counterparty_chat_id: int = None,
    counterparty_name: str = None,
):
    conn = get_conn()
    conn.execute(
        """INSERT INTO budget_history
           (chat_id, display_name, change_amount, new_amount, reason,
            counterparty_chat_id, counterparty_name, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            chat_id, display_name_, change_amount, new_amount, reason,
            counterparty_chat_id, counterparty_name, datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


def get_budget_history(chat_id: int = None, limit: int = 20) -> list:
    conn = get_conn()
    if chat_id is not None:
        rows = conn.execute(
            "SELECT * FROM budget_history WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM budget_history ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    conn.close()
    return rows


def is_agent_runtime_enabled() -> bool:
    """Рантайм-переключатель ИИ-агента (таблица agent_runtime_state) —
    в отличие от AGENT_MODE_ENABLED/AGENT_MODE_CHAT_IDS, не требует
    перезапуска процесса: читается заново на каждое сообщение, поэтому
    /agent_off действует мгновенно и откатывает всех на старую (regex)
    логику, если с агентом что-то не так."""
    conn = get_conn()
    row = conn.execute("SELECT enabled FROM agent_runtime_state WHERE id = 1").fetchone()
    conn.close()
    if row is None:
        return True
    return bool(row["enabled"])


def set_agent_runtime_enabled(enabled: bool):
    conn = get_conn()
    conn.execute(
        "INSERT INTO agent_runtime_state (id, enabled) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled",
        (1 if enabled else 0,),
    )
    conn.commit()
    conn.close()


def set_personal_budget(chat_id: int, amount: float, display_name_: str = None):
    previous = get_personal_budget(chat_id)
    previous_amount = previous["amount"] if previous else 0.0
    conn = get_conn()
    conn.execute(
        """INSERT INTO personal_budget (chat_id, amount, start_date, display_name)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET
               amount=excluded.amount, start_date=excluded.start_date,
               display_name=excluded.display_name""",
        (chat_id, amount, datetime.now().isoformat(), display_name_),
    )
    conn.commit()
    conn.close()
    log_budget_change(
        chat_id, display_name_, amount - previous_amount, amount,
        "set" if previous is None else "adjust",
    )
    logger.info(
        "Изменение личного бюджета: chat_id=%s, кто=%s, было=%s, стало=%s",
        chat_id,
        display_name_,
        previous["amount"] if previous else None,
        amount,
    )


def get_personal_budget(chat_id: int):
    conn = get_conn()
    row = conn.execute(
        "SELECT amount, display_name, start_date FROM personal_budget WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    conn.close()
    return row


def resolve_budget_amount(chat_id: int, raw: str):
    """Разбирает введённую сумму личного бюджета.

    Если строка начинается с '+' или '-', это изменение уже заданного
    бюджета на эту величину (например "+500" добавит 500 к текущему).
    Иначе — новая абсолютная сумма, как раньше.

    Возвращает (amount, error): amount — None, если строка вообще не похожа
    на число (вызывающий код сам решает, что делать дальше); error — текст
    ошибки, если число распозналось, но применить его нельзя (изменение без
    текущего бюджета)."""
    raw = raw.strip()
    # "- 4000" (с пробелом после знака) — тоже коррекция на -4000, а не
    # нераспознанная строка: float() сам по себе пробел не прощает.
    raw = re.sub(r"^([+-])\s+", r"\1", raw)
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return None, None

    if raw[:1] in ("+", "-"):
        current = get_personal_budget(chat_id)
        if not current:
            return None, "Личный бюджет ещё не задан — сначала укажите точную сумму, без + или -."
        if current["start_date"] < current_period_start():
            return None, (
                "В этом отчётном периоде вы ещё не задавали личный бюджет "
                "(он обнулён после начала нового периода) — сначала укажите "
                "точную сумму, без + или -."
            )
        return current["amount"] + value, None

    return value, None


def transfer_personal_budget(from_chat_id: int, to_chat_id: int, amount: float):
    """Переводит amount (в сомах) из личного бюджета from_chat_id в личный
    бюджет to_chat_id. Общий семейный бюджет (сумма всех личных) не
    меняется — деньги просто перекладываются между людьми.

    Возвращает (ok, error)."""
    if amount <= 0:
        return False, "Сумма должна быть больше нуля"
    if from_chat_id == to_chat_id:
        return False, "Нельзя перевести самому себе"
    sender = get_personal_budget(from_chat_id)
    if not sender:
        return False, "У вас не задан личный бюджет"
    if sender["amount"] < amount:
        return False, "Недостаточно средств в личном бюджете"
    receiver = get_personal_budget(to_chat_id)
    if not receiver:
        return False, "У получателя не задан личный бюджет"

    conn = get_conn()
    conn.execute(
        "UPDATE personal_budget SET amount = amount - ? WHERE chat_id = ?",
        (amount, from_chat_id),
    )
    conn.execute(
        "UPDATE personal_budget SET amount = amount + ? WHERE chat_id = ?",
        (amount, to_chat_id),
    )
    conn.commit()
    conn.close()
    log_budget_change(
        from_chat_id, sender["display_name"], -amount, sender["amount"] - amount,
        "transfer_out", to_chat_id, receiver["display_name"],
    )
    log_budget_change(
        to_chat_id, receiver["display_name"], amount, receiver["amount"] + amount,
        "transfer_in", from_chat_id, sender["display_name"],
    )
    logger.info(
        "Перевод личного бюджета: %s -> %s, сумма=%s", from_chat_id, to_chat_id, amount
    )
    return True, None


def get_all_personal_budgets():
    conn = get_conn()
    rows = conn.execute(
        "SELECT chat_id, amount, display_name FROM personal_budget ORDER BY display_name"
    ).fetchall()
    conn.close()
    return rows


def get_shared_budget_total() -> float:
    conn = get_conn()
    row = conn.execute("SELECT COALESCE(SUM(amount), 0) AS total FROM personal_budget").fetchone()
    conn.close()
    return row["total"]


def get_or_create_category_id(name: str) -> int:
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
    conn.commit()
    row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
    conn.close()
    return row["id"]


def get_categories() -> list:
    conn = get_conn()
    rows = conn.execute("SELECT name FROM categories ORDER BY id").fetchall()
    conn.close()
    return [r["name"] for r in rows]


def add_expense(chat_id: int, added_by: str, amount: float, description: str, category: str = None):
    category_id = get_or_create_category_id(category) if category else None
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO expenses (chat_id, added_by, amount, description, created_at, category_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (chat_id, added_by, amount, description, datetime.now().isoformat(), category_id),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def save_expense_message_map(chat_id: int, message_id: int, expense_ids: list):
    """Запоминает, какие id трат описывает конкретное сообщение бота —
    чтобы ответ пользователя ("удали", "исправь на ...") на это сообщение
    можно было применить к нужным записям, а не угадывать."""
    if not expense_ids:
        return
    conn = get_conn()
    conn.execute(
        """INSERT INTO expense_message_map (chat_id, message_id, expense_ids, created_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(chat_id, message_id) DO UPDATE SET expense_ids=excluded.expense_ids""",
        (chat_id, message_id, json.dumps(expense_ids), datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def get_expense_ids_for_message(chat_id: int, message_id: int):
    conn = get_conn()
    row = conn.execute(
        "SELECT expense_ids FROM expense_message_map WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return json.loads(row["expense_ids"])


def get_expenses_by_ids(expense_ids: list):
    if not expense_ids:
        return []
    conn = get_conn()
    placeholders = ",".join("?" for _ in expense_ids)
    rows = conn.execute(
        f"SELECT e.id, e.amount, e.description, e.added_by, e.created_at, c.name AS category "
        f"FROM expenses e LEFT JOIN categories c ON e.category_id = c.id "
        f"WHERE e.id IN ({placeholders})",
        expense_ids,
    ).fetchall()
    conn.close()
    return rows


def delete_expenses_by_ids(expense_ids: list):
    if not expense_ids:
        return
    conn = get_conn()
    placeholders = ",".join("?" for _ in expense_ids)
    conn.execute(f"DELETE FROM expenses WHERE id IN ({placeholders})", expense_ids)
    conn.commit()
    conn.close()
    logger.info("Удалены траты по ответу пользователя: id=%s", expense_ids)


async def correct_expenses_description(expense_ids: list, new_description: str):
    """Переписывает описание (и пересчитывает категорию) для трат — когда
    пользователь отвечает на сообщение бота 'исправь на ...'."""
    if not expense_ids:
        return
    category = await determine_category(new_description)
    category_id = get_or_create_category_id(category)
    conn = get_conn()
    placeholders = ",".join("?" for _ in expense_ids)
    conn.execute(
        f"UPDATE expenses SET description = ?, category_id = ? WHERE id IN ({placeholders})",
        [new_description, category_id] + expense_ids,
    )
    conn.commit()
    conn.close()
    logger.info(
        "Исправлено описание трат по ответу пользователя: id=%s -> %s",
        expense_ids,
        new_description,
    )


def correct_expenses_amount(expense_ids: list, new_amount: float):
    if not expense_ids:
        return
    conn = get_conn()
    placeholders = ",".join("?" for _ in expense_ids)
    conn.execute(
        f"UPDATE expenses SET amount = ? WHERE id IN ({placeholders})",
        [new_amount] + expense_ids,
    )
    conn.commit()
    conn.close()
    logger.info("Исправлена сумма трат по ответу пользователя: id=%s -> %s", expense_ids, new_amount)


def resolve_category_name(raw: str):
    """Сопоставляет введённое пользователем название категории ('исправь
    категорию на продукты') с одной из CATEGORIES — без учёта регистра и с
    допуском на небольшую опечатку. Возвращает None, если ни одна категория
    не похожа достаточно сильно (тогда НЕ угадываем)."""
    low = raw.strip().lower()
    for c in CATEGORIES:
        if c.lower() == low:
            return c
    lowered = [c.lower() for c in CATEGORIES]
    matches = difflib.get_close_matches(low, lowered, n=1, cutoff=0.72)
    if matches:
        return CATEGORIES[lowered.index(matches[0])]
    return None


def correct_expenses_category(expense_ids: list, category_name: str):
    if not expense_ids:
        return
    category_id = get_or_create_category_id(category_name)
    conn = get_conn()
    placeholders = ",".join("?" for _ in expense_ids)
    conn.execute(
        f"UPDATE expenses SET category_id = ? WHERE id IN ({placeholders})",
        [category_id] + expense_ids,
    )
    conn.commit()
    conn.close()
    logger.info(
        "Исправлена категория трат по ответу пользователя: id=%s -> %s",
        expense_ids,
        category_name,
    )


def get_expenses(since: str = None, until: str = None):
    conn = get_conn()
    base_query = (
        "SELECT e.amount, e.description, e.added_by, e.created_at, c.name AS category "
        "FROM expenses e LEFT JOIN categories c ON e.category_id = c.id "
    )
    conditions = []
    params = []
    if since:
        conditions.append("e.created_at >= ?")
        params.append(since)
    if until:
        conditions.append("e.created_at < ?")
        params.append(until)
    query = base_query
    if conditions:
        query += "WHERE " + " AND ".join(conditions) + " "
    query += "ORDER BY e.created_at"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return rows


def get_cached_category(description: str):
    conn = get_conn()
    row = conn.execute(
        "SELECT c.name AS category FROM category_cache cc "
        "JOIN categories c ON cc.category_id = c.id "
        "WHERE cc.description = ?",
        (description.strip().lower(),),
    ).fetchone()
    conn.close()
    return row["category"] if row else None


def cache_category(description: str, category: str):
    category_id = get_or_create_category_id(category)
    conn = get_conn()
    conn.execute(
        """INSERT INTO category_cache (description, category_id) VALUES (?, ?)
           ON CONFLICT(description) DO UPDATE SET category_id=excluded.category_id""",
        (description.strip().lower(), category_id),
    )
    conn.commit()
    conn.close()


def add_shopping_items(items: list, added_by: str):
    conn = get_conn()
    now = datetime.now().isoformat()
    for item in items:
        item = item.strip()
        if item:
            conn.execute(
                "INSERT INTO shopping_list (item, done, added_by, created_at) VALUES (?, 0, ?, ?)",
                (item, added_by, now),
            )
    conn.commit()
    conn.close()


def get_shopping_list():
    # Выполненные (вычёркнутые) пункты показываем первыми — так все
    # отмеченные покупки видно сразу сверху, а не вперемешку с остальными.
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, item, done FROM shopping_list ORDER BY done DESC, id"
    ).fetchall()
    conn.close()
    return rows


def shopping_clear_done_markup(rows=None):
    """Инлайн-кнопка "Убрать выполненное" под списком покупок — только если
    есть вычёркнутые пункты, иначе None (не трогает главное меню-клавиатуру)."""
    if rows is None:
        rows = get_shopping_list()
    if not any(r["done"] for r in rows):
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(REMOVE_DONE_BUTTON_TEXT, callback_data=REMOVE_DONE_CALLBACK)]]
    )


def shopping_list_is_empty() -> bool:
    conn = get_conn()
    total = conn.execute("SELECT COUNT(*) AS c FROM shopping_list").fetchone()["c"]
    conn.close()
    return total == 0


def clear_shopping_list_if_complete():
    conn = get_conn()
    total = conn.execute("SELECT COUNT(*) AS c FROM shopping_list").fetchone()["c"]
    if total > 0:
        remaining = conn.execute(
            "SELECT COUNT(*) AS c FROM shopping_list WHERE done = 0"
        ).fetchone()["c"]
        if remaining == 0:
            conn.execute("DELETE FROM shopping_list")
            conn.commit()
    conn.close()


def delete_done_shopping_items() -> list:
    """Удаляет только уже выполненные (зачёркнутые) пункты, не трогая
    оставшиеся. Возвращает названия удалённых пунктов."""
    conn = get_conn()
    rows = conn.execute("SELECT item FROM shopping_list WHERE done = 1").fetchall()
    names = [r["item"] for r in rows]
    if names:
        conn.execute("DELETE FROM shopping_list WHERE done = 1")
        conn.commit()
    conn.close()
    return names


def _mark_shopping_ids_done(ids: list):
    if not ids:
        return
    conn = get_conn()
    for item_id in ids:
        conn.execute("UPDATE shopping_list SET done = 1 WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()


def _delete_shopping_ids(ids: list):
    if not ids:
        return
    conn = get_conn()
    for item_id in ids:
        conn.execute("DELETE FROM shopping_list WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()


def rename_shopping_item(item_id: int, new_name: str) -> bool:
    """Переименовывает пункт списка покупок (правка опечатки/формулировки
    вручную — из мини-приложения). Возвращает False, если пункта с таким
    id нет или новое название пустое."""
    new_name = new_name.strip()
    if not new_name:
        return False
    conn = get_conn()
    cur = conn.execute("UPDATE shopping_list SET item = ? WHERE id = ?", (new_name, item_id))
    conn.commit()
    updated = cur.rowcount > 0
    conn.close()
    return updated


async def find_matching_shopping_items(text: str) -> list:
    """Ищет невыполненные пункты списка покупок, соответствующие тексту
    (описание траты либо произвольный список). Возвращает список (id, item).

    Сначала пробует простое совпадение подстрок (быстро и бесплатно), а если
    ничего не нашлось — просит Gemini сопоставить по смыслу: одно и то же
    название может быть в разных падежах или расшифровано голосом чуть
    иначе («билевую верёвку» vs «бельевая верёвка»)."""
    text_lower = text.strip().lower()
    if not text_lower:
        return []

    conn = get_conn()
    rows = conn.execute("SELECT id, item FROM shopping_list WHERE done = 0").fetchall()
    conn.close()
    if not rows:
        return []

    matched = []
    for r in rows:
        item_lower = r["item"].strip().lower()
        if item_lower and (item_lower in text_lower or text_lower in item_lower):
            matched.append((r["id"], r["item"]))

    if not matched and gemini_client:
        items = [(r["id"], r["item"]) for r in rows]
        gemini_ids = await match_shopping_items_with_gemini(text, items)
        id_to_name = {iid: item for iid, item in items}
        matched = [(iid, id_to_name[iid]) for iid in gemini_ids if iid in id_to_name]

    return matched


async def mark_matching_shopping_items_done(text: str) -> list:
    """Пункты списка покупок, соответствующие купленному товару, вычёркиваются
    (не удаляются) — остаются видны в списке, наверху. Если после этого все
    пункты выполнены, список очищается целиком."""
    matches = await find_matching_shopping_items(text)
    _mark_shopping_ids_done([iid for iid, _ in matches])
    if matches:
        clear_shopping_list_if_complete()
    return [name for _, name in matches]


async def mark_shopping_items_done_by_names(names: list) -> list:
    matched = []
    for name in names:
        matched.extend(await mark_matching_shopping_items_done(name))
    return matched


async def delete_matching_shopping_items(text: str) -> list:
    matches = await find_matching_shopping_items(text)
    _delete_shopping_ids([iid for iid, _ in matches])
    return [name for _, name in matches]


async def delete_shopping_items_by_names(names: list) -> list:
    deleted = []
    for name in names:
        deleted.extend(await delete_matching_shopping_items(name))
    return deleted


def get_spent_since(since: str, until: str = None) -> float:
    conn = get_conn()
    if until:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses "
            "WHERE created_at >= ? AND created_at < ?",
            (since, until),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses WHERE created_at >= ?",
            (since,),
        ).fetchone()
    conn.close()
    return row["total"]


def get_spent_since_by_chat(chat_id: int, since: str, until: str = None) -> float:
    conn = get_conn()
    if until:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses "
            "WHERE chat_id = ? AND created_at >= ? AND created_at < ?",
            (chat_id, since, until),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses "
            "WHERE chat_id = ? AND created_at >= ?",
            (chat_id, since),
        ).fetchone()
    conn.close()
    return row["total"]


def display_name(user) -> str:
    if user.first_name:
        return user.first_name
    if user.username:
        return f"@{user.username}"
    return str(user.id)


def get_configured_admin_chat_id():
    """ADMIN_CHAT_ID из .env, если задан, имеет приоритет (так было у уже
    работающих установок бота). Если его нет — админ, самостоятельно
    назначенный через /start при первом запуске (см. bootstrap в start())."""
    if ADMIN_CHAT_ID is not None:
        return ADMIN_CHAT_ID
    conn = get_conn()
    row = conn.execute("SELECT admin_chat_id FROM bot_settings WHERE id = 1").fetchone()
    conn.close()
    return row["admin_chat_id"] if row and row["admin_chat_id"] else None


def set_admin_chat_id(chat_id: int):
    conn = get_conn()
    conn.execute(
        """INSERT INTO bot_settings (id, admin_chat_id) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET admin_chat_id=excluded.admin_chat_id""",
        (chat_id,),
    )
    conn.commit()
    conn.close()


def is_admin(chat_id: int) -> bool:
    admin_id = get_configured_admin_chat_id()
    return admin_id is not None and chat_id == admin_id


def get_invite_code() -> str:
    """Постоянный код приглашения (пока админ не перевыпустит через
    /invite new). Создаётся лениво при первом запросе."""
    conn = get_conn()
    row = conn.execute("SELECT invite_code FROM bot_settings WHERE id = 1").fetchone()
    if row and row["invite_code"]:
        code = row["invite_code"]
        conn.close()
        return code
    code = secrets.token_urlsafe(8)
    conn.execute(
        """INSERT INTO bot_settings (id, invite_code) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET invite_code=excluded.invite_code""",
        (code,),
    )
    conn.commit()
    conn.close()
    return code


def regenerate_invite_code() -> str:
    code = secrets.token_urlsafe(8)
    conn = get_conn()
    conn.execute(
        """INSERT INTO bot_settings (id, invite_code) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET invite_code=excluded.invite_code""",
        (code,),
    )
    conn.commit()
    conn.close()
    return code


def check_invite_code(code: str) -> bool:
    conn = get_conn()
    row = conn.execute("SELECT invite_code FROM bot_settings WHERE id = 1").fetchone()
    conn.close()
    return bool(row and row["invite_code"] and row["invite_code"] == code)


def invalidate_invite_code():
    """Деактивирует текущую ссылку-приглашение после того, как кто-то по ней
    уже присоединился — она одноразовая. Новую выдаёт /invite."""
    conn = get_conn()
    conn.execute("UPDATE bot_settings SET invite_code = NULL WHERE id = 1")
    conn.commit()
    conn.close()



ADMIN_CONTACT = "@aleksandr_kai"
REPO_URL = "https://github.com/Aleksandr-Kai/family-budget-bot"

FLYER_TEXT = (
    "👋 Это приватный семейный бот учёта расходов.\n\n"
    "Что умеет:\n"
    "• Записывает траты по тексту, голосом или по фото чека\n"
    "• Сам определяет категорию расхода\n"
    "• У каждого свой личный бюджет, общий — это их сумма\n"
    "• Общий список покупок с автосверкой при тратах\n"
    "• Подробные и краткие отчёты за день, период, по категориям\n\n"
    "Работает прямо на домашнем ПК — не нужно арендовать сервер и платить "
    "абонплату, всё бесплатно. Все данные под вашим контролем, никуда не "
    "передаются."
)

FLYER_KEYBOARD = InlineKeyboardMarkup(
    [[InlineKeyboardButton("Хочу такого же себе", callback_data="want_own_bot")]]
)


async def handle_want_own_bot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(
        "Это открытый проект — поставить себе можно самостоятельно, бесплатно, "
        "за 10-15 минут, без программирования:\n\n"
        f"{REPO_URL}\n\n"
        "Там же — пошаговая инструкция INSTALL.md (получить токен у @BotFather, "
        "запустить установочный скрипт). Бот сразу персональный — только для "
        "вашей семьи, никто чужой доступа не получит.\n\n"
        f"Если что-то не получается — пишите: {ADMIN_CONTACT}"
    )


async def ensure_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Проверяет, разрешён ли чату доступ к боту.

    Доступ выдаётся только по инвайт-ссылке (/invite); если его нет — просто
    показывает рекламную листовку незнакомому пользователю и возвращает
    False, чтобы вызывающий хендлер прервал обработку.
    """
    chat_id = update.effective_chat.id
    if is_admin(chat_id):
        return True

    if get_access_status(chat_id) == "approved":
        return True

    await update.effective_message.reply_text(FLYER_TEXT, reply_markup=FLYER_KEYBOARD)
    return False


async def agent_off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Аварийный откат: мгновенно выключает ИИ-агента для всех чатов и
    возвращает всех на старую (regex) логику — без перезапуска процесса.
    Использовать, если агент начал искажать данные."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    set_agent_runtime_enabled(False)
    await update.message.reply_text(
        "ИИ-агент выключен для всех чатов. Бот работает по старой логике. "
        "Включить обратно — /agent_on."
    )


async def agent_on_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отменяет /agent_off. Агент реально заработает только если также
    включены AGENT_MODE_ENABLED/AGENT_MODE_CHAT_IDS в .env."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    set_agent_runtime_enabled(True)
    if AGENT_MODE_ENABLED:
        await update.message.reply_text("ИИ-агент снова включён.")
    else:
        await update.message.reply_text(
            "Рантайм-флаг снят, но AGENT_MODE_ENABLED в .env выключен — "
            "агент всё ещё не будет работать, пока не включить его там."
        )


async def agent_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    runtime = is_agent_runtime_enabled()
    chat_ids = ", ".join(str(c) for c in sorted(AGENT_MODE_CHAT_IDS)) or "все чаты"
    await update.message.reply_text(
        "AGENT_MODE_ENABLED (.env): " + ("да" if AGENT_MODE_ENABLED else "нет") + "\n"
        "Рантайм-флаг (/agent_off, /agent_on): " + ("включён" if runtime else "выключен") + "\n"
        "Chat ID с доступом: " + chat_ids
    )


MINIAPP_SERVICES = ("money-control-webapp.service", "money-control-webapp-tunnel.service")


async def restart_miniapp_services() -> dict:
    """Перезапускает backend и Cloudflare-туннель Mini App. Бот работает на
    той же машине, что и systemd user-сервисы, поэтому можно управлять ими
    напрямую через systemctl --user, без ssh.

    Лечит типичную причину «Mini App недоступен»: quick-туннель Cloudflare
    протухает ('Unauthorized: Tunnel not found' в логе), сам процесс при
    этом жив, поэтому systemd (Restart=on-failure) его не перезапускает —
    нужен явный restart. tunnel_watch.sh сам подхватит новый адрес туннеля
    в .env и перезапустит money-control-bot — здесь это делать не нужно."""
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "restart", *MINIAPP_SERVICES,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        return {"ok": False, "error": stderr.decode(errors="replace")[:500]}

    await asyncio.sleep(6)

    status_proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "is-active", *MINIAPP_SERVICES,
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await status_proc.communicate()
    statuses = stdout.decode().split()
    webapp_status = statuses[0] if len(statuses) > 0 else "?"
    tunnel_status = statuses[1] if len(statuses) > 1 else "?"
    return {
        "ok": webapp_status == "active" and tunnel_status == "active",
        "webapp_status": webapp_status,
        "tunnel_status": tunnel_status,
    }


async def restart_miniapp_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    await update.message.reply_text("Перезапускаю Mini App (backend + туннель)…")
    result = await restart_miniapp_services()
    if "error" in result:
        await update.message.reply_text(f"Не удалось перезапустить: {result['error']}")
        return
    status_line = f"backend: {result['webapp_status']}, туннель: {result['tunnel_status']}"
    if result["ok"]:
        await update.message.reply_text(
            f"Готово, {status_line}. Если адрес туннеля сменился — он уже обновлён "
            "автоматически (tunnel_watch.sh сам правит .env и перезапускает бота)."
        )
    else:
        await update.message.reply_text(f"Перезапустил, но статус подозрительный: {status_line}.")


async def invite_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админская команда — присылает одноразовую ссылку-приглашение в
    семью. Перешедший по ней сразу получает доступ (без ручного одобрения),
    после чего ссылка деактивируется сама. /invite new — перевыпустить
    ссылку, не дожидаясь перехода (старая перестанет работать)."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return

    if context.args and context.args[0] == "new":
        code = regenerate_invite_code()
        prefix = "Новая ссылка (старая больше не работает):\n\n"
    else:
        code = get_invite_code()
        prefix = "Ссылка-приглашение в семью:\n\n"

    bot_username = context.bot.username
    link = f"https://t.me/{bot_username}?start=inv_{code}"
    await update.message.reply_text(
        f"{prefix}{link}\n\n"
        "Перешедший по ней сразу получает доступ к боту, после чего ссылка "
        "одноразовая и перестаёт работать. Нужна ещё для кого-то — вызови "
        "/invite заново."
    )


def _member_remove_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🗑 Удалить из бота", callback_data=f"remove_member:{chat_id}")]]
    )


async def members_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админская команда — список приглашённых (кроме самого админа), с
    кнопкой отзыва доступа у каждого."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return

    rows = list_approved_members()
    if not rows:
        await update.message.reply_text("В семье пока нет приглашённых участников.")
        return

    for r in rows:
        who = r["full_name"] or (f"@{r['username']}" if r["username"] else str(r["chat_id"]))
        await update.message.reply_text(
            f"{who} (id {r['chat_id']})",
            reply_markup=_member_remove_keyboard(r["chat_id"]),
        )


async def handle_remove_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("Только администратор может это делать.", show_alert=True)
        return

    target_chat_id = int(query.data.split(":")[1])
    await query.answer()
    if revoke_access(target_chat_id):
        await query.edit_message_text(f"🗑 Доступ отозван (id {target_chat_id}).")
        try:
            await context.bot.send_message(
                target_chat_id,
                "Администратор отозвал ваш доступ к боту. Чтобы вернуться — "
                "понадобится новая ссылка-приглашение.",
            )
        except Exception:
            logger.exception("Не удалось уведомить пользователя об отзыве доступа")
    else:
        await query.edit_message_text("Этот участник уже не имеет доступа.")


HELP_TEXT = (
    "Это семейный бот учёта расходов. Каждый участник задаёт свой личный "
    "бюджет — общий бюджет и общий остаток считаются как сумма личных.\n\n"
    "Как вносить траты — любым способом:\n"
    "  • Текстом: 40 вода / 150 сок / 2х500 связь (количество × цена)\n"
    "    Можно несколько строк сразу — каждая станет отдельным расходом. "
    "Сложные фразы вроде «такси 350 и кофе 120» тоже распознаются.\n"
    "  • Голосом: просто скажите, что и за сколько купили — бот расшифрует "
    "и распознает сумму сам.\n"
    "  • Фото чека или скриншота оплаты — бот сам прочитает сумму и что куплено "
    "(в том числе несколько позиций сразу).\n\n"
    "Список покупок:\n"
    "  купить молоко, хлеб и яйца — добавить пункты (текстом или голосом, "
    "через запятую или «и»)\n"
    "  выполнено молоко, хлеб / удали сыр из списка покупок — отметить "
    "выполненным или удалить. Формулировка не обязана быть точной — "
    "понимает и обычный порядок слов, не только стандартные фразы.\n"
    "  удали из списка выполненные — убрать только уже зачёркнутые пункты\n"
    "При внесении любой траты (текст/голос/фото) бот сам сверяется со списком "
    "и вычёркивает совпавшие пункты. Когда всё куплено — список исчезает.\n\n"
    "Кнопки ниже — быстрый доступ к расходам, категориям, списку покупок и "
    "бюджету. Значок рядом с полем ввода открывает мини-приложение — там же "
    "статистика по месяцам и (для администратора) настройка отчётного периода."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    # Самостоятельная установка: если админ ещё не назначен (ни в .env, ни
    # в базе) — первый, кто напишет боту /start, автоматически им становится.
    if get_configured_admin_chat_id() is None:
        set_admin_chat_id(chat_id)
        await set_admin_command_menu(context.bot, chat_id)
        await update.message.reply_text(
            "👋 Это новая установка бота, администратор ещё не назначен — "
            "теперь это вы.\n\n"
            "Чтобы позвать остальных членов семьи, отправьте /invite — пришлю "
            "ссылку, по которой они сразу получат доступ, без вашего "
            "подтверждения на каждого."
        )
        await update.message.reply_text(HELP_TEXT, reply_markup=menu_keyboard(chat_id))
        return

    # Переход по инвайт-ссылке (t.me/<bot>?start=inv_<code>) — доступ сразу,
    # без ожидания решения администратора.
    if context.args and context.args[0].startswith("inv_") and not is_admin(chat_id):
        if get_access_status(chat_id) != "approved":
            code = context.args[0][len("inv_"):]
            if check_invite_code(code):
                user = update.effective_user
                grant_access_via_invite(chat_id, user.username, user.first_name)
                invalidate_invite_code()
                await update.message.reply_text("✅ Вы присоединились по приглашению!")
            else:
                await update.message.reply_text("Ссылка-приглашение недействительна.")

    if not await ensure_access(update, context):
        return
    await update.message.reply_text(HELP_TEXT, reply_markup=menu_keyboard(chat_id))
    if is_admin(chat_id):
        await update.message.reply_text(
            "Вы администратор. /invite — ссылка для мгновенного доступа родным."
        )


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    total_budget = get_shared_budget_total()
    if total_budget == 0:
        await update.message.reply_text(
            "Общий бюджет пока не задан — никто не задал личный бюджет. "
            "Используйте /mybudget <сумма>."
        )
        return
    period_start = current_period_start()
    spent = get_spent_since(period_start)
    remaining = total_budget - spent
    period_str = datetime.fromisoformat(period_start).strftime("%d.%m.%Y")
    LABEL_WIDTH = 16
    lines = [
        f"{'Общий бюджет':<{LABEL_WIDTH}}{fmt(total_budget)}",
        f"{'Период с':<{LABEL_WIDTH}}{period_str}",
        f"{'Потрачено':<{LABEL_WIDTH}}{fmt(spent)}",
        f"{'Остаток':<{LABEL_WIDTH}}{fmt(remaining)}",
    ]
    table = "\n".join(lines)
    await update.message.reply_text(f"<pre>{table}</pre>", parse_mode=ParseMode.HTML)


BUDGET_INPUT_TIMEOUT_SECONDS = 60


async def _cancel_budget_wait_after_timeout(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Если пользователь не ответил на запрос суммы бюджета за отведённое
    время — снимаем режим ожидания сами, чтобы случайное сообщение позже
    не было принято за ввод бюджета."""
    await asyncio.sleep(BUDGET_INPUT_TIMEOUT_SECONDS)
    if not context.user_data.get("awaiting_personal_budget"):
        return
    context.user_data.pop("awaiting_personal_budget", None)
    try:
        await context.bot.send_message(
            chat_id,
            "⌛ Время на ввод суммы бюджета истекло, отменено.",
            reply_markup=menu_keyboard(chat_id),
        )
    except Exception:
        logger.exception("Не удалось отправить уведомление об истечении таймаута ввода бюджета")


ALL_COMMANDS_HELP = [
    ("/start", "Помощь / главное меню"),
    ("/balance", "Общий бюджет семьи"),
    ("/mybudget", "Задать/изменить личный бюджет"),
    ("/mybalance", "Мой личный остаток"),
    ("/allbudgets", "Бюджеты всех участников"),
    ("/today", "Расходы за сегодня"),
    ("/expenses", "Расходы за текущий период"),
    ("/summary", "Расходы по дням"),
    ("/categories", "Итоги по категориям"),
    ("/months", "Статистика по месяцам"),
    ("/shopping", "Список покупок"),
    ("/miniapp", "Открыть мини-приложение"),
    ("/invite", "Пригласить в семью (админ)"),
    ("/members", "Список приглашённых + отозвать доступ (админ)"),
    ("/agent_off", "Выключить ИИ-агента (админ)"),
    ("/agent_on", "Включить ИИ-агента (админ)"),
    ("/agent_status", "Статус ИИ-агента (админ)"),
    ("/restart_miniapp", "Перезапустить Mini App (админ)"),
]


async def commands_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    width = max(len(cmd) for cmd, _ in ALL_COMMANDS_HELP) + 1
    lines = [f"{html.escape(cmd):<{width}}{html.escape(desc)}" for cmd, desc in ALL_COMMANDS_HELP]
    await update.message.reply_text(f"<pre>{chr(10).join(lines)}</pre>", parse_mode=ParseMode.HTML)


async def mybudget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    chat_id = update.effective_chat.id
    who = display_name(update.effective_user)
    if context.args:
        amount, error = resolve_budget_amount(chat_id, context.args[0])
        if error:
            await update.message.reply_text(error)
            return
        if amount is None:
            await update.message.reply_text(
                "Не удалось распознать сумму. Примеры: /mybudget 10000, /mybudget +500, /mybudget -300"
            )
            return
        context.user_data.pop("awaiting_personal_budget", None)
        set_personal_budget(chat_id, amount, who)
        await update.message.reply_text(f"Личный бюджет: {fmt(amount)}.")
    else:
        context.user_data["awaiting_personal_budget"] = True
        asyncio.create_task(_cancel_budget_wait_after_timeout(chat_id, context))
        await update.message.reply_text(
            "Введите сумму вашего личного бюджета (можно со знаком + или -, "
            "чтобы изменить текущий бюджет на эту величину):",
            reply_markup=CANCEL_KEYBOARD,
        )


async def mybalance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    chat_id = update.effective_chat.id
    budget = get_personal_budget(chat_id)
    if not budget:
        await update.message.reply_text(
            "Личный бюджет ещё не задан. Используйте /mybudget <сумма>."
        )
        return
    period_start = current_period_start()
    spent = get_spent_since_by_chat(chat_id, period_start)
    remaining = budget["amount"] - spent
    period_str = datetime.fromisoformat(period_start).strftime("%d.%m.%Y")
    await update.message.reply_text(
        f"Личный бюджет: {fmt(budget['amount'])}\n"
        f"Отчётный период: с {period_str}\n"
        f"Потрачено лично: {fmt(spent)}\n"
        f"Остаток: {fmt(remaining)}"
    )


async def all_personal_budgets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return

    rows = get_all_personal_budgets()
    if not rows:
        await update.message.reply_text("Личные бюджеты пока никто не задавал.")
        return

    LABEL_WIDTH = 14
    SEP_W = 24

    def block(title: str, budget: float, spent: float) -> str:
        return (
            f"{title}\n"
            f"{'  Бюджет:':<{LABEL_WIDTH}}{fmt(budget)}\n"
            f"{'  Потрачено:':<{LABEL_WIDTH}}{fmt(spent)}\n"
            f"{'  Остаток:':<{LABEL_WIDTH}}{fmt(budget - spent)}"
        )

    period_start = current_period_start()
    blocks = []
    total_budget = 0.0
    total_spent = 0.0
    for r in rows:
        spent = get_spent_since_by_chat(r["chat_id"], period_start)
        who = r["display_name"] or str(r["chat_id"])
        blocks.append(block(who, r["amount"], spent))
        total_budget += r["amount"]
        total_spent += spent
    blocks.append(block("Итого", total_budget, total_spent))

    table = f"\n{'-' * SEP_W}\n".join(blocks)
    await update.message.reply_text(f"<pre>{table}</pre>", parse_mode=ParseMode.HTML)


def build_expense_lines(rows) -> list:
    """Строки детальной таблицы расходов (Сумма/Описание/Кто) с разбивкой по
    дням — включая заголовок, разделитель и итог. Не объединяет в строку,
    чтобы вызывающий код мог разбить длинный отчёт на несколько сообщений."""
    TABLE_W = 34
    SUM_W, WHO_W = 5, 5
    DESC_W = TABLE_W - SUM_W - WHO_W - 2  # 2 разделителя-пробела между колонками

    header = f"{'Сумма':>{SUM_W}} {'Описание':<{DESC_W}} {'Кто':<{WHO_W}}"
    lines = [header, ""]
    total = 0.0
    prev_day = None
    for r in rows:
        created = datetime.fromisoformat(r["created_at"])
        if created.day != prev_day:
            if prev_day is not None:
                lines.append("")
            lines.append(f"{created.day} {MONTHS_GEN[created.month - 1]}")
            prev_day = created.day

        amount_str = fmt(r["amount"])
        desc = html.escape(r["description"])[: DESC_W - 2]
        who = html.escape(r["added_by"] or "?")[:WHO_W]
        lines.append(f"{amount_str:>{SUM_W}} {desc:<{DESC_W}} {who:<{WHO_W}}")
        total += r["amount"]
    lines.append("-" * TABLE_W)
    lines.append(f"Итого: {fmt(total)}")

    return lines


def render_expenses_table(rows) -> str:
    return "\n".join(build_expense_lines(rows))


# Реальный лимит длины текста сообщения в Telegram — 4096 символов. Оставляем
# запас на обёртку <pre></pre>, чтобы длинный отчёт не улетел с ошибкой
# "Message is too long", а автоматически разбился на несколько сообщений.
TELEGRAM_MESSAGE_LIMIT = 4000


async def send_lines_chunked(update: Update, lines: list):
    chunks = []
    current: list = []
    current_len = 0
    for line in lines:
        added_len = len(line) + 1  # + перевод строки
        if current and current_len + added_len > TELEGRAM_MESSAGE_LIMIT:
            chunks.append(current)
            current = []
            current_len = 0
        current.append(line)
        current_len += added_len
    if current:
        chunks.append(current)

    for chunk in chunks:
        text = "\n".join(chunk)
        await update.message.reply_text(f"<pre>{text}</pre>", parse_mode=ParseMode.HTML)


async def today_expenses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    today_start = datetime.now().replace(
        hour=0, minute=0, second=0, microsecond=0
    ).isoformat()
    rows = get_expenses(today_start)

    if not rows:
        await update.message.reply_text("Сегодня расходов пока нет.")
        return

    await send_lines_chunked(update, build_expense_lines(rows))


async def expenses_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    since = current_period_start()
    rows = get_expenses(since)

    if not rows:
        await update.message.reply_text("Расходов за текущий период пока нет.")
        return

    await send_lines_chunked(update, build_expense_lines(rows))


def build_category_summary_lines(rows) -> list:
    """Краткий отчёт: по каждому дню — суммы по категориям и итог за день."""
    SUM_W = 6
    SEP_W = 24

    by_day = {}
    order = []
    for r in rows:
        day = datetime.fromisoformat(r["created_at"]).date()
        if day not in by_day:
            by_day[day] = {}
            order.append(day)
        category = r["category"] or "Другое"
        by_day[day][category] = by_day[day].get(category, 0.0) + r["amount"]

    lines = [f"{'Сумма':>{SUM_W}} Категория", ""]
    grand_total = 0.0
    for day in order:
        lines.append(f"{day.day} {MONTHS_GEN[day.month - 1].upper()}")
        cats = sorted(by_day[day].items(), key=lambda kv: -kv[1])
        day_total = 0.0
        for category, amount in cats:
            lines.append(f"{fmt(amount):>{SUM_W}} {html.escape(category)}")
            day_total += amount
        lines.append("-" * SEP_W)
        lines.append(f"{fmt(day_total):>{SUM_W}} Итого за день")
        grand_total += day_total
        lines.append("")
    lines.append("-" * SEP_W)
    lines.append(f"Итого: {fmt(grand_total)}")

    return lines


async def expenses_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    since = current_period_start()
    rows = get_expenses(since)

    if not rows:
        await update.message.reply_text("Расходов за текущий период пока нет.")
        return

    await send_lines_chunked(update, build_category_summary_lines(rows))


def build_category_totals_lines(rows) -> list:
    """Итоги по категориям за весь период (без разбивки по дням)."""
    SUM_W = 6
    SEP_W = 24

    totals = {}
    for r in rows:
        category = r["category"] or "Другое"
        totals[category] = totals.get(category, 0.0) + r["amount"]

    lines = [f"{'Сумма':>{SUM_W}} Категория", ""]
    grand_total = 0.0
    for category, amount in sorted(totals.items(), key=lambda kv: -kv[1]):
        lines.append(f"{fmt(amount):>{SUM_W}} {html.escape(category)}")
        grand_total += amount
    lines.append("-" * SEP_W)
    lines.append(f"Итого: {fmt(grand_total)}")

    return lines


async def category_totals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    since = current_period_start()
    rows = get_expenses(since)

    if not rows:
        await update.message.reply_text("Расходов за текущий период пока нет.")
        return

    await send_lines_chunked(update, build_category_totals_lines(rows))


def build_monthly_category_lines(rows) -> list:
    """По каждому календарному месяцу (за всё время) — суммы по категориям
    и итог за месяц."""
    SUM_W = 6
    SEP_W = 24

    by_month = {}
    order = []
    for r in rows:
        dt = datetime.fromisoformat(r["created_at"])
        key = (dt.year, dt.month)
        if key not in by_month:
            by_month[key] = {}
            order.append(key)
        category = r["category"] or "Другое"
        by_month[key][category] = by_month[key].get(category, 0.0) + r["amount"]

    lines = [f"{'Сумма':>{SUM_W}} Категория", ""]
    grand_total = 0.0
    for year, month in order:
        lines.append(f"{MONTHS_NOM[month - 1].upper()} {year}")
        cats = sorted(by_month[(year, month)].items(), key=lambda kv: -kv[1])
        month_total = 0.0
        for category, amount in cats:
            lines.append(f"{fmt(amount):>{SUM_W}} {html.escape(category)}")
            month_total += amount
        lines.append("-" * SEP_W)
        lines.append(f"{fmt(month_total):>{SUM_W}} Итого за месяц")
        grand_total += month_total
        lines.append("")
    lines.append("-" * SEP_W)
    lines.append(f"Итого: {fmt(grand_total)}")

    return lines


async def monthly_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    rows = get_expenses()

    if not rows:
        await update.message.reply_text("Расходов пока нет.")
        return

    await send_lines_chunked(update, build_monthly_category_lines(rows))


async def save_candidates_and_reply(
    update: Update,
    chat_id: int,
    who: str,
    candidates: list,
    failed: list,
    notes: list = None,
):
    """Сохраняет распознанные траты (с учётом лимита личного бюджета) и
    отправляет пользователю сводку. `candidates` — список (tag, amount,
    description), `failed` — нераспознанные фрагменты текста, `notes` —
    замечания об автокоррекции/неуверенности в отдельных словах (см.
    review_single_word_description) — чтобы исправление не было "тихим"."""
    period_start = current_period_start()
    personal_budget = get_personal_budget(chat_id)
    remaining = None
    if personal_budget:
        remaining = personal_budget["amount"] - get_spent_since_by_chat(chat_id, period_start)

    accepted = []
    over_budget = []
    for tag, amount, description in candidates:
        if remaining is not None and amount > remaining:
            over_budget.append((tag, amount, description))
            continue
        accepted.append((tag, amount, description))
        if remaining is not None:
            remaining -= amount

    # Категории и сверка со списком покупок дёргают Gemini — делаем это для
    # всех принятых позиций параллельно, а не по очереди, иначе чек из
    # нескольких новых товаров обрабатывается минутами.
    categories = await asyncio.gather(
        *(determine_category(description) for _, _, description in accepted)
    )
    shopping_matches = await asyncio.gather(
        *(mark_matching_shopping_items_done(description) for _, _, description in accepted)
    )
    matched_shopping_items = []
    new_expense_ids = []
    for (tag, amount, description), category, matches in zip(accepted, categories, shopping_matches):
        new_expense_ids.append(add_expense(chat_id, who, amount, description, category))
        matched_shopping_items.extend(matches)

    reply_lines = [
        f"{tag} {fmt(a)} — {d} ({cat})"
        for (tag, a, d), cat in zip(accepted, categories)
    ]
    if notes:
        reply_lines.append("ℹ️ " + "; ".join(notes))
    if failed:
        reply_lines.append("Не распознано: " + "; ".join(failed))
    if over_budget:
        reply_lines.append(
            "⛔ Превышает остаток вашего личного бюджета, не сохранено: "
            + "; ".join(f"{fmt(a)} — {d}" for _, a, d in over_budget)
        )
    if matched_shopping_items:
        reply_lines.append(
            "☑️ Отмечено в списке покупок: " + ", ".join(matched_shopping_items)
        )

    if accepted and remaining is not None:
        reply_lines.append(f"Остаток личного бюджета: {fmt(remaining)}")

    if notes:
        reply_lines.append(
            "Если что-то распознано неверно — ответьте на это сообщение "
            "«удали», «исправь сумму на …», «исправь название на …» или "
            "«исправь категорию на …»."
        )

    if reply_lines:
        sent = await update.message.reply_text("\n".join(reply_lines))
        if new_expense_ids:
            save_expense_message_map(chat_id, sent.message_id, new_expense_ids)

    if matched_shopping_items:
        await notify_if_shopping_list_cleared()


# Голосовая расшифровка не всегда даёт идеально чистый текст — допускаем
# небольшое вступление перед триггерным словом ("так, купить...", "ещё
# купить...") и разные формы глагола ("купить"/"купи"/"купите").
_FILLER = r"(?:(?:так|ну|ещё|и ещё|надо|нужно|давай|окей|окай)[\s,]+)*"
BUY_PREFIX_RE = re.compile(
    rf"^{_FILLER}куп(?:ить|и|ите)\b[\s,:;\-–—]*(.+)$", re.IGNORECASE | re.DOTALL
)
DONE_LIST_PREFIX_RE = re.compile(
    rf"^{_FILLER}(?:выполнено по списку|куплено|купил(?:а)?)\b[\s,:;\-–—]*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
DELETE_PREFIX_RE = re.compile(
    rf"^{_FILLER}удали(?:ть)? из списка\b[\s,:;\-–—]*(.+)$", re.IGNORECASE | re.DOTALL
)

# Ответ (reply) на сообщение бота про добавленную трату — "удали"/"исправь
# на ...": правка уже сохранённой записи, см. handle_text. Проверяются по
# порядку: сначала конкретное поле (сумма/название/категория), и только
# если поле не названо явно — общий вариант "исправь на ..." (угадываем по
# содержимому: число -> сумма, иначе -> название).
CORRECT_AMOUNT_REPLY_RE = re.compile(
    rf"^{_FILLER}(?:исправь|поменяй|замени)\s+сумму\s+на\s+(\d+(?:[.,]\d+)?)\s*[.!]*$",
    re.IGNORECASE,
)
CORRECT_CATEGORY_REPLY_RE = re.compile(
    rf"^{_FILLER}(?:исправь|поменяй|замени)\s+категори[юя]\s+на\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
CORRECT_DESCRIPTION_REPLY_RE = re.compile(
    rf"^{_FILLER}(?:исправь|поменяй|замени)\s+(?:название|описание|товар|услугу|покупку|слово)\s+на\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
CORRECT_EXPENSE_REPLY_RE = re.compile(
    rf"^{_FILLER}(?:исправь|поменяй|замени)\s+на\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
DELETE_EXPENSE_REPLY_RE = re.compile(
    rf"^{_FILLER}удали(?:ть)?(?:\s+(?:это|её|эту запись|эту трату|запись|трату))?\s*[.!]*$",
    re.IGNORECASE,
)
# Разделители пунктов списка: запятая, перенос строки или отдельное слово "и"
# ("бельевую верёвку и бэйдж" — это два пункта, не один).
ITEM_SPLIT_RE = re.compile(r",|\n|\bи\b", re.IGNORECASE)


def split_items(text: str) -> list:
    return [i.strip(" .") for i in ITEM_SPLIT_RE.split(text) if i.strip(" .")]


async def handle_buy_message(update: Update, who: str, items_text: str):
    items = split_items(items_text)
    if not items:
        await update.message.reply_text("Не понял, что добавить в список покупок.")
        return
    items = await normalize_items_to_nominative(items)
    add_shopping_items(items, who)
    lines = "\n".join(f"• {html.escape(i)}" for i in items)
    await broadcast_message(
        f"🛒 {who} добавил(а) в список покупок:\n{lines}",
        parse_mode=ParseMode.HTML,
    )


async def handle_done_list_message(update: Update, items_text: str):
    names = split_items(items_text)
    matched = await mark_shopping_items_done_by_names(names)
    if matched:
        await update.message.reply_text("Отмечено как выполнено: " + ", ".join(matched))
        await notify_if_shopping_list_cleared()
    else:
        await update.message.reply_text("Не нашёл совпадений в списке покупок.")


async def remove_done_shopping_items_and_reply(update: Update):
    deleted = delete_done_shopping_items()
    if deleted:
        await update.message.reply_text("Удалены выполненные пункты: " + ", ".join(deleted))
        await notify_if_shopping_list_cleared()
    else:
        await update.message.reply_text("Выполненных пунктов пока нет.")


async def handle_delete_from_shopping_message(update: Update, items_text: str):
    if await is_delete_all_done_request(items_text):
        await remove_done_shopping_items_and_reply(update)
        return

    names = split_items(items_text)
    deleted = await delete_shopping_items_by_names(names)
    if deleted:
        await update.message.reply_text("Удалено из списка покупок: " + ", ".join(deleted))
        await notify_if_shopping_list_cleared()
    else:
        await update.message.reply_text("Не нашёл совпадений в списке покупок.")


async def process_expense_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    who: str,
    text: str,
):
    """Общая обработка сообщения (текстового или расшифрованного голосового):
    сначала проверяет команды списка покупок по фиксированным фразам
    («купить …», «выполнено по списку …»), затем — свободной формулировкой
    через ИИ (см. classify_shopping_intent), и только если это вообще не
    про список покупок — пытается распознать траты."""
    stripped = text.strip()

    m = BUY_PREFIX_RE.match(stripped)
    if m:
        await handle_buy_message(update, who, m.group(1))
        return

    m = DONE_LIST_PREFIX_RE.match(stripped)
    if m:
        await handle_done_list_message(update, m.group(1))
        return

    m = DELETE_PREFIX_RE.match(stripped)
    if m:
        await handle_delete_from_shopping_message(update, m.group(1))
        return

    intent_data = await classify_shopping_intent(stripped)
    if intent_data:
        intent = intent_data["intent"]
        items_text = ", ".join(intent_data.get("items") or [])
        if intent == "add" and items_text:
            await handle_buy_message(update, who, items_text)
            return
        if intent == "done" and items_text:
            await handle_done_list_message(update, items_text)
            return
        if intent == "delete" and items_text:
            await handle_delete_from_shopping_message(update, items_text)
            return
        if intent == "delete_all_done":
            await remove_done_shopping_items_and_reply(update)
            return

    saved = []
    failed = []
    notes = []
    for line in text.splitlines():
        parsed = parse_expense_line(line)
        if parsed:
            amount, description = parsed
            description, note = review_single_word_description(description)
            if note:
                notes.append(note)
            saved.append((amount, description))
        elif line.strip():
            failed.append(line.strip())

    ai_saved = []
    if failed and (gemini_client or DEEPSEEK_API_KEY):
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        ai_result = await parse_with_gemini("\n".join(failed))
        if ai_result:
            for amount, description in ai_result:
                description, note = review_single_word_description(description)
                if note:
                    notes.append(note)
                ai_saved.append((amount, description))
            failed = []

    if not saved and not ai_saved and not failed:
        return

    candidates = [("✅", a, d) for a, d in saved] + [("🤖", a, d) for a, d in ai_saved]
    await save_candidates_and_reply(update, chat_id, who, candidates, failed, notes)


def build_expense_summary_lines(chat_id: int, expense_ids: list) -> list:
    """Строки вида исходного подтверждения ('✅ 80 — лепёшки (Продукты)') по
    уже сохранённым тратам — используется, чтобы после правки показать не
    голый факт ("исправлено: сумма 80"), а тот же отчёт целиком, но с уже
    исправленными данными."""
    rows = get_expenses_by_ids(expense_ids)
    by_id = {r["id"]: r for r in rows}
    lines = [
        f"✅ {fmt(by_id[eid]['amount'])} — {by_id[eid]['description']} "
        f"({by_id[eid]['category'] or 'Другое'})"
        for eid in expense_ids
        if eid in by_id
    ]
    period_start = current_period_start()
    personal_budget = get_personal_budget(chat_id)
    if personal_budget:
        remaining = personal_budget["amount"] - get_spent_since_by_chat(chat_id, period_start)
        lines.append(f"Остаток личного бюджета: {fmt(remaining)}")
    return lines


async def reply_with_corrected_summary(update: Update, chat_id: int, expense_ids: list):
    """Отправляет 'Исправлено:' + отчёт по уже исправленным тратам, и
    запоминает это новое сообщение за теми же expense_ids — чтобы можно
    было поправить что-то ещё, ответив уже на него."""
    lines = ["Исправлено:"] + build_expense_summary_lines(chat_id, expense_ids)
    sent = await update.message.reply_text("\n".join(lines))
    save_expense_message_map(chat_id, sent.message_id, expense_ids)


async def try_handle_expense_correction_reply(update: Update, chat_id: int, text: str) -> bool:
    """Если сообщение — ответ (reply) на сообщение бота о добавленной трате
    и в нём распознана команда правки/удаления, выполняет её и возвращает
    True. Общее для текстовых и голосовых сообщений (голосовое, отправленное
    reply'ем на подтверждение, должно восприниматься так же, см.
    handle_voice)."""
    reply_to = update.message.reply_to_message
    if not (reply_to and reply_to.from_user and reply_to.from_user.is_bot):
        return False
    expense_ids = get_expense_ids_for_message(chat_id, reply_to.message_id)
    if not expense_ids:
        return False

    stripped = text.strip()

    m = CORRECT_AMOUNT_REPLY_RE.match(stripped)
    if m:
        new_amount = float(m.group(1).replace(",", "."))
        correct_expenses_amount(expense_ids, new_amount)
        await reply_with_corrected_summary(update, chat_id, expense_ids)
        return True

    m = CORRECT_CATEGORY_REPLY_RE.match(stripped)
    if m:
        raw_category = m.group(1).strip(" .")
        category = resolve_category_name(raw_category)
        if not category:
            await update.message.reply_text(
                "Не знаю такой категории. Доступные: " + ", ".join(CATEGORIES)
            )
            return True
        correct_expenses_category(expense_ids, category)
        await reply_with_corrected_summary(update, chat_id, expense_ids)
        return True

    m = CORRECT_DESCRIPTION_REPLY_RE.match(stripped)
    if m:
        new_description = m.group(1).strip(" .")
        await correct_expenses_description(expense_ids, new_description)
        await reply_with_corrected_summary(update, chat_id, expense_ids)
        return True

    m = CORRECT_EXPENSE_REPLY_RE.match(stripped)
    if m:
        raw_value = m.group(1).strip(" .")
        try:
            new_amount = float(raw_value.replace(",", "."))
        except ValueError:
            new_amount = None
        if new_amount is not None:
            correct_expenses_amount(expense_ids, new_amount)
        else:
            await correct_expenses_description(expense_ids, raw_value)
        await reply_with_corrected_summary(update, chat_id, expense_ids)
        return True

    if DELETE_EXPENSE_REPLY_RE.match(stripped):
        delete_expenses_by_ids(expense_ids)
        await update.message.reply_text("Удалено.")
        return True

    return False


async def try_handle_with_agent(update: Update, chat_id: int, who: str, text: str) -> bool:
    """Если для этого chat_id включён ИИ-агент — отдаёт ему сообщение целиком
    и возвращает True. Внутри agent_core.agent_turn любые ошибки уже
    превращены в обычный текстовый ответ, поэтому здесь это не нужно
    подхватывать: если вернули True, сообщением больше никто не занимается
    (иначе старая логика задвоила бы запись траты).

    Пустой AGENT_MODE_CHAT_IDS означает «без ограничения по chat_id» (для
    прод-запуска на всех). is_agent_runtime_enabled() — рантайм-кнопка
    аварийного отката на старую логику (см. /agent_off), которая действует
    сразу, без перезапуска процесса."""
    if not AGENT_MODE_ENABLED:
        return False
    if AGENT_MODE_CHAT_IDS and chat_id not in AGENT_MODE_CHAT_IDS:
        return False
    if not is_agent_runtime_enabled():
        return False
    import shutil

    import agent_core

    agent_core.init_agent_db()
    reply, image_paths, report_chunks = await agent_core.agent_turn(chat_id, who, text)
    for path in image_paths:
        try:
            with open(path, "rb") as f:
                await update.message.reply_photo(photo=f)
        except Exception:
            logger.exception("Не удалось отправить картинку таблицы %s", path)
    if image_paths:
        shutil.rmtree(os.path.dirname(image_paths[0]), ignore_errors=True)
    for chunk in report_chunks:
        try:
            await update.message.reply_text(f"<pre>{chunk}</pre>", parse_mode=ParseMode.HTML)
        except Exception:
            logger.exception("Не удалось отправить отчёт агента")
    if reply:
        await update.message.reply_text(reply, reply_markup=menu_keyboard(chat_id))
    return True


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    chat_id = update.effective_chat.id
    current_chat_id.set(chat_id)
    who = display_name(update.effective_user)
    text = update.message.text or ""

    if await try_handle_expense_correction_reply(update, chat_id, text):
        return

    menu_actions = {
        MENU_TODAY: today_expenses,
        MENU_SUMMARY: expenses_summary,
        MENU_CATEGORIES: category_totals,
        MENU_SHOPPING: shopping_list_cmd,
        MENU_BUDGET: all_personal_budgets,
        MENU_SET_BUDGET: mybudget,
        MENU_COMMANDS: commands_list_cmd,
    }
    action = menu_actions.get(text.strip())
    if action:
        await action(update, context)
        return

    if context.user_data.get("awaiting_personal_budget"):
        if text.strip() == CANCEL_TEXT:
            context.user_data.pop("awaiting_personal_budget", None)
            await update.message.reply_text("Отменено.", reply_markup=menu_keyboard(chat_id))
            return
        amount, error = resolve_budget_amount(chat_id, text)
        if amount is not None:
            context.user_data.pop("awaiting_personal_budget", None)
            set_personal_budget(chat_id, amount, who)
            await update.message.reply_text(
                f"Личный бюджет: {fmt(amount)}.", reply_markup=menu_keyboard(chat_id)
            )
            return
        # Пока не введут число или не нажмут "Отмена" — остаёмся в режиме
        # ожидания суммы бюджета. Ни в коем случае не пытаемся распознать
        # ввод как расход, иначе опечатка в сумме бюджета попадёт в траты.
        await update.message.reply_text(
            error or "Не удалось распознать сумму. Введите число (можно со знаком "
            "+ или -, чтобы изменить текущий бюджет) или нажмите «Отмена».",
            reply_markup=CANCEL_KEYBOARD,
        )
        return

    if await try_handle_with_agent(update, chat_id, who, text):
        return

    await process_expense_text(update, context, chat_id, who, text)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return

    if is_admin(update.effective_chat.id) and (update.message.caption or "").strip().lower() == "icon":
        photo = update.message.photo[-1]
        tg_file = await context.bot.get_file(photo.file_id)
        await tg_file.download_to_drive(os.path.join(BASE_DIR, "uploaded_icon.jpg"))
        await update.message.reply_text("Сохранил файл как uploaded_icon.jpg.")
        return

    if not gemini_client:
        await update.message.reply_text(
            "Распознавание изображений недоступно (не настроен Gemini)."
        )
        return

    chat_id = update.effective_chat.id
    current_chat_id.set(chat_id)
    who = display_name(update.effective_user)

    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass

    photo = update.message.photo[-1]
    tg_file = await context.bot.get_file(photo.file_id)
    image_bytes = bytes(await tg_file.download_as_bytearray())

    result = await parse_image_with_gemini(image_bytes)
    if result is None:
        await update.message.reply_text(
            "Не удалось обработать изображение (ошибка распознавания)."
        )
        return
    if not result:
        await update.message.reply_text(
            "Не нашёл на изображении никаких трат — похоже, это не чек и не "
            "подтверждение платежа."
        )
        return

    receipt_text = (
        "[Распознано на фото чека, это не слова пользователя, а результат OCR — "
        "обработай как список трат:]\n"
        + "\n".join(f"- {description} — {fmt(amount)}" for amount, description in result)
        + "\nЗапиши каждую позицию через record_expense (подбери категорию по смыслу "
        "для каждой; если подходящей категории нет — сначала вызови create_category). "
        "Когда всё записано, коротко подтверди результат одним сообщением."
    )
    if await try_handle_with_agent(update, chat_id, who, receipt_text):
        return

    candidates = [("🤖", a, d) for a, d in result]
    await save_candidates_and_reply(update, chat_id, who, candidates, [])


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    if not gemini_client:
        await update.message.reply_text(
            "Распознавание голосовых недоступно (не настроен Gemini)."
        )
        return

    context.user_data.pop("awaiting_personal_budget", None)

    chat_id = update.effective_chat.id
    current_chat_id.set(chat_id)
    who = display_name(update.effective_user)

    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass

    voice = update.message.voice
    tg_file = await context.bot.get_file(voice.file_id)
    audio_bytes = bytes(await tg_file.download_as_bytearray())

    text = await transcribe_voice_with_gemini(audio_bytes, mime_type=voice.mime_type or "audio/ogg")
    if text is None:
        await update.message.reply_text(
            "Не удалось обработать голосовое (ошибка распознавания)."
        )
        return
    if not text:
        await update.message.reply_text("Не расслышал ничего в этом голосовом.")
        return

    if await try_handle_expense_correction_reply(update, chat_id, text):
        return

    if await try_handle_with_agent(update, chat_id, who, text):
        return

    await process_expense_text(update, context, chat_id, who, text)


async def shopping_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    rows = get_shopping_list()
    if not rows:
        await update.message.reply_text("Нет запланированных покупок.")
        return
    lines = []
    for i, r in enumerate(rows, 1):
        item_text = f"{i}. {html.escape(r['item'])}"
        if r["done"]:
            item_text = f"<s>{item_text}</s>"
        lines.append(item_text)
    await update.message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=shopping_clear_done_markup(rows)
    )


async def handle_shopping_clear_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    deleted = delete_done_shopping_items()
    if deleted:
        await query.edit_message_text("Удалены выполненные пункты: " + ", ".join(deleted))
        await notify_if_shopping_list_cleared()
    else:
        await query.edit_message_text("Выполненных пунктов пока нет.")
    await query.answer()


async def experimental_report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    if not EXPERIMENTAL_REPORT_URL:
        await update.message.reply_text("Экспериментальный отчёт сейчас не настроен.")
        return
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("📊 Открыть отчёт", web_app=WebAppInfo(url=EXPERIMENTAL_REPORT_URL))]]
    )
    await update.message.reply_text(
        "Экспериментальный вид отчёта — адаптивная HTML-страница, открывается "
        "прямо внутри Telegram.",
        reply_markup=keyboard,
    )


async def experimental_miniapp_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("Команда доступна только администратору.")
        return
    if not EXPERIMENTAL_MINIAPP_URL:
        await update.message.reply_text("Мини-приложение сейчас не настроено.")
        return
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🚀 Открыть мини-приложение", web_app=WebAppInfo(url=EXPERIMENTAL_MINIAPP_URL))]]
    )
    await update.message.reply_text(
        "Прототип мини-приложения — дашборд, расходы, категории, список покупок.",
        reply_markup=keyboard,
    )


async def set_admin_command_menu(bot, admin_chat_id: int):
    """Админский набор слэш-команд, виден только в чате самого админа."""
    await bot.set_my_commands(
        [
            BotCommand("start", "Помощь / главное меню"),
            BotCommand("invite", "Пригласить в семью"),
            BotCommand("members", "Участники + отозвать доступ"),
            BotCommand("reportbeta", "🧪 Экспериментально: Отчёт"),
            BotCommand("miniapp", "Открыть мини-приложение"),
        ],
        scope=BotCommandScopeChat(chat_id=admin_chat_id),
    )


async def post_init(app: Application):
    # Основная навигация теперь — кнопки главного меню (см.
    # MAIN_MENU_KEYBOARD) и мини-приложение, а не список слэш-команд.
    # Команды оставлены минимально — как резерв для тех, кто печатает их
    # руками, плюс специальные админские, которым нет места среди кнопок.
    await app.bot.set_my_commands([BotCommand("start", "Помощь / главное меню")])
    admin_chat_id = get_configured_admin_chat_id()
    if admin_chat_id:
        await set_admin_command_menu(app.bot, admin_chat_id)

    # Кнопка меню (значок рядом с полем ввода) открывает мини-приложение
    # напрямую, а не список команд — если URL не настроен (например, в
    # локальной отладке без туннеля), откатываемся на обычное меню команд.
    if EXPERIMENTAL_MINIAPP_URL:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть", web_app=WebAppInfo(url=EXPERIMENTAL_MINIAPP_URL)
            )
        )
    else:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonDefault())

    asyncio.create_task(period_watcher_loop())


def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN не задан (проверьте файл .env)")

    init_db()

    # По умолчанию PTB обрабатывает обновления по одному за раз, поэтому
    # долгий запрос к Gemini (голосовое, фото чека) от одного пользователя
    # блокирует ответы на команды других — включаем параллельную обработку.
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .concurrent_updates(True)
        .build()
    )

    global telegram_bot
    telegram_bot = app.bot

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("mybudget", mybudget))
    app.add_handler(CommandHandler("commands", commands_list_cmd))
    app.add_handler(CommandHandler("mybalance", mybalance))
    app.add_handler(CommandHandler("allbudgets", all_personal_budgets))
    app.add_handler(CommandHandler("today", today_expenses))
    app.add_handler(CommandHandler("expenses", expenses_list))
    app.add_handler(CommandHandler("summary", expenses_summary))
    app.add_handler(CommandHandler("categories", category_totals))
    app.add_handler(CommandHandler("months", monthly_stats))
    app.add_handler(CommandHandler("shopping", shopping_list_cmd))
    app.add_handler(CommandHandler("invite", invite_cmd))
    app.add_handler(CommandHandler("members", members_cmd))
    app.add_handler(CommandHandler("agent_off", agent_off_cmd))
    app.add_handler(CommandHandler("agent_on", agent_on_cmd))
    app.add_handler(CommandHandler("agent_status", agent_status_cmd))
    app.add_handler(CommandHandler("restart_miniapp", restart_miniapp_cmd))
    app.add_handler(CommandHandler("reportbeta", experimental_report_cmd))
    app.add_handler(CommandHandler("miniapp", experimental_miniapp_cmd))
    app.add_handler(CallbackQueryHandler(handle_want_own_bot, pattern=r"^want_own_bot$"))
    app.add_handler(CallbackQueryHandler(handle_remove_member, pattern=r"^remove_member:"))
    app.add_handler(
        CallbackQueryHandler(handle_shopping_clear_done_callback, pattern=rf"^{REMOVE_DONE_CALLBACK}$")
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))

    app.run_polling()


if __name__ == "__main__":
    main()
