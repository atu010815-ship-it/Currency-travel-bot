"""Telegram travel wallet backed by exchangerate.host and local SQLite."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Iterator

import requests
import telebot
from babel import Locale
from babel.numbers import get_territory_currencies
from dotenv import load_dotenv
from telebot import types


BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "travel_wallet.sqlite3"
API_URL = "https://api.exchangerate.host/convert"
REQUEST_TIMEOUT = 20
CENT = Decimal("0.01")
RATE_PRECISION = Decimal("0.00000001")

load_dotenv(BASE_DIR / ".env")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
# Existing project configuration uses CURRENCY_API_KEY. The second name is
# accepted as a clearer alias for new .env files.
EXCHANGE_ACCESS_KEY = (
    os.getenv("CURRENCY_API_KEY", "").strip()
    or os.getenv("EXCHANGERATE_ACCESS_KEY", "").strip()
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("travel_wallet")


class ExchangeRateError(Exception):
    """Raised when exchangerate.host cannot return a usable conversion."""


def connect_db() -> Iterator[sqlite3.Connection]:
    """Yield a short-lived SQLite connection with row access by column name."""
    connection = sqlite3.connect(DATABASE_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    yield from connect_db()


def initialize_database() -> None:
    with database() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                active_trip_id INTEGER
            );

            CREATE TABLE IF NOT EXISTS trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL REFERENCES users(telegram_id),
                origin_country TEXT NOT NULL,
                destination_country TEXT NOT NULL,
                home_currency TEXT NOT NULL,
                travel_currency TEXT NOT NULL,
                rate REAL NOT NULL CHECK(rate > 0),
                home_balance REAL NOT NULL,
                travel_balance REAL NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER NOT NULL REFERENCES trips(id),
                travel_amount REAL NOT NULL CHECK(travel_amount > 0),
                home_amount REAL NOT NULL CHECK(home_amount > 0),
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS expenses_trip_date_idx
                ON expenses(trip_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS trips_owner_idx ON trips(owner_id);
            """
        )
        expense_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(expenses)")
        }
        if "category" not in expense_columns:
            connection.execute(
                "ALTER TABLE expenses ADD COLUMN category TEXT NOT NULL DEFAULT 'Другое'"
            )
        if "status" not in expense_columns:
            connection.execute(
                "ALTER TABLE expenses ADD COLUMN status TEXT NOT NULL DEFAULT 'incurred'"
            )


def convert(amount: Decimal, source: str, target: str) -> Decimal:
    """Convert using the required exchangerate.host /convert endpoint only."""
    if not EXCHANGE_ACCESS_KEY:
        raise ExchangeRateError(
            "Не задан ключ API. Добавьте CURRENCY_API_KEY в файл .env."
        )

    try:
        response = requests.get(
            API_URL,
            params={
                "access_key": EXCHANGE_ACCESS_KEY,
                "from": source,
                "to": target,
                "amount": str(amount),
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as error:
        logger.warning("Exchange API request failed: %s", error)
        raise ExchangeRateError(
            "Не удалось выполнить запрос к курсу. Попробуйте чуть позже."
        ) from error
    except ValueError as error:
        raise ExchangeRateError(
            "Сервис вернул некорректный ответ. Попробуйте позже."
        ) from error

    if not isinstance(payload, dict) or not payload.get("success"):
        api_error = payload.get("error", {}) if isinstance(payload, dict) else {}
        code = api_error.get("code", "") if isinstance(api_error, dict) else ""
        logger.info("Exchange API rejected conversion, code=%s", code)
        raise ExchangeRateError(
            f"Не удалось получить курс {source} → {target}. "
            "Проверьте валюты и настройки ключа API."
        )

    result = payload.get("result")
    try:
        converted = Decimal(str(result))
    except (InvalidOperation, TypeError):
        raise ExchangeRateError("В ответе API нет корректного курса обмена.")
    if not converted.is_finite() or converted < 0:
        raise ExchangeRateError("Сервис вернул некорректный курс.")
    return converted


def lookup_territory_code(country: str) -> str | None:
    """Resolve a country name in English or Russian to its ISO territory code."""
    normalized = " ".join(country.strip().casefold().split())
    if re.fullmatch(r"[a-zA-Z]{3}", country.strip()):
        return None

    territory_names: dict[str, str] = {}
    for locale_code in ("ru", "en"):
        locale = Locale.parse(locale_code)
        for territory_code, territory_name in locale.territories.items():
            if isinstance(territory_name, str):
                territory_names[" ".join(territory_name.casefold().split())] = territory_code

    # Common Russian aliases accepted by users.
    territory_names.update(
        {
            "россия": "RU",
            "рф": "RU",
            "китай": "CN",
            "сша": "US",
            "великобритания": "GB",
            "англия": "GB",
            "южная корея": "KR",
            "корея": "KR",
            "оаэ": "AE",
            "эмираты": "AE",
            "чехия": "CZ",
            "нидерланды": "NL",
            "тай": "TH",
            "турция": "TR",
            "индия": "IN",
            "япония": "JP",
            "таиланд": "TH",
            "вьетнам": "VN",
            "казахстан": "KZ",
            "узбекистан": "UZ",
            "грузия": "GE",
            "египет": "EG",
        }
    )

    return territory_names.get(normalized)


def country_flag(country: str) -> str:
    """Return the flag emoji for a recognized ISO alpha-2 territory code."""
    territory_code = lookup_territory_code(country)
    if not territory_code or not re.fullmatch(r"[A-Z]{2}", territory_code):
        return "🌍"
    return "".join(chr(127397 + ord(letter)) for letter in territory_code)


def country_label(country: str) -> str:
    return f"{country_flag(country)} {country}"


def lookup_currency(country: str) -> str | None:
    """Resolve a country name or three-letter currency code."""
    if re.fullmatch(r"[a-zA-Z]{3}", country.strip()):
        return country.strip().upper()

    territory_code = lookup_territory_code(country)
    if not territory_code:
        return None
    currencies = get_territory_currencies(
        territory_code, tender=True, non_tender=False
    )
    return currencies[0] if currencies else None


def parse_amount(text: str) -> Decimal | None:
    normalized = text.strip().replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d{1,4})?", normalized):
        return None
    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


def money(value: Decimal | float | int, currency: str) -> str:
    amount = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    rendered = f"{amount:,.2f}".replace(",", " ")
    if rendered.endswith(".00"):
        rendered = rendered[:-3]
    elif rendered.endswith("0"):
        rendered = rendered[:-1]
    return f"{rendered} {currency}"


def rate_text(value: Decimal | float) -> str:
    rendered = f"{Decimal(str(value)).quantize(RATE_PRECISION):f}".rstrip("0").rstrip(".")
    return rendered or "0"


def ensure_user(telegram_id: int) -> None:
    with database() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO users (telegram_id) VALUES (?)", (telegram_id,)
        )


def active_trip(telegram_id: int) -> sqlite3.Row | None:
    with database() as connection:
        return connection.execute(
            """SELECT trips.* FROM users
               JOIN trips ON trips.id = users.active_trip_id
               WHERE users.telegram_id = ? AND trips.owner_id = ?""",
            (telegram_id, telegram_id),
        ).fetchone()


def trip_by_id(telegram_id: int, trip_id: int) -> sqlite3.Row | None:
    with database() as connection:
        return connection.execute(
            "SELECT * FROM trips WHERE id = ? AND owner_id = ?",
            (trip_id, telegram_id),
        ).fetchone()


def main_menu() -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("\U0001F9F3 \u041d\u043e\u0432\u043e\u0435 \u043f\u0443\u0442\u0435\u0448\u0435\u0441\u0442\u0432\u0438\u0435", callback_data="menu:new"))
    keyboard.add(types.InlineKeyboardButton("\U0001F4B3 \u0420\u0430\u0441\u0445\u043e\u0434\u044b", callback_data="menu:expenses"))
    keyboard.add(types.InlineKeyboardButton("\U0001F30D \u041c\u043e\u0438 \u043f\u0443\u0442\u0435\u0448\u0435\u0441\u0442\u0432\u0438\u044f", callback_data="menu:trips"))
    keyboard.add(types.InlineKeyboardButton("\U0001F4B0 \u0411\u0430\u043b\u0430\u043d\u0441", callback_data="menu:balance"))
    keyboard.add(types.InlineKeyboardButton("\U0001F9FE \u0418\u0441\u0442\u043e\u0440\u0438\u044f \u0440\u0430\u0441\u0445\u043e\u0434\u043e\u0432", callback_data="menu:history"))
    keyboard.add(types.InlineKeyboardButton("\U0001F4B1 \u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u043a\u0443\u0440\u0441", callback_data="menu:rate"))
    keyboard.add(types.InlineKeyboardButton("\U0001F4A1 \u041f\u043e\u0434\u0441\u043a\u0430\u0437\u043a\u0430", callback_data="menu:help"))
    keyboard.add(types.InlineKeyboardButton("\U0001F6AA \u0412\u044b\u0445\u043e\u0434", callback_data="menu:exit"))
    return keyboard


EXPENSE_CATEGORIES = {
    "restaurant": "\U0001F37D \u0420\u0435\u0441\u0442\u043e\u0440\u0430\u043d\u044b",
    "taxi": "\U0001F695 \u0422\u0430\u043a\u0441\u0438",
    "shopping": "\U0001F6CD \u0428\u043e\u043f\u0438\u043d\u0433",
    "excursion": "\U0001F5FA \u042d\u043a\u0441\u043a\u0443\u0440\u0441\u0438\u0438",
    "entertainment": "\U0001F3AD \u0420\u0430\u0437\u0432\u043b\u0435\u043d\u0438\u044f",
    "hotel": "\U0001F3E8 \u041f\u0440\u043e\u0436\u0438\u0432\u0430\u043d\u0438\u0435",
    "food": "\U0001F957 \u041f\u0440\u043e\u0434\u0443\u043a\u0442\u044b",
    "health": "\U0001FA7A \u0417\u0434\u043e\u0440\u043e\u0432\u044c\u0435",
    "other": "\U0001F4E6 \u0414\u0440\u0443\u0433\u043e\u0435",
}


def expense_type_menu() -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("\U0001F4C5 \u041f\u043b\u0430\u043d\u0438\u0440\u0443\u0435\u043c\u044b\u0435", callback_data="expense:types:planned"))
    keyboard.add(types.InlineKeyboardButton("\u2705 \u041f\u043e\u043d\u0435\u0441\u0451\u043d\u043d\u044b\u0435", callback_data="expense:types:incurred"))
    keyboard.add(types.InlineKeyboardButton("\U0001F3E0 \u0413\u043b\u0430\u0432\u043d\u043e\u0435 \u043c\u0435\u043d\u044e", callback_data="menu:home"))
    return keyboard


def expense_category_menu(expense_type: str) -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    for category_key, category_label in EXPENSE_CATEGORIES.items():
        keyboard.add(types.InlineKeyboardButton(category_label, callback_data=f"expense:category:{expense_type}:{category_key}"))
    keyboard.add(types.InlineKeyboardButton("\u21a9\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="menu:expenses"))
    keyboard.add(types.InlineKeyboardButton("\U0001F3E0 \u0413\u043b\u0430\u0432\u043d\u043e\u0435 \u043c\u0435\u043d\u044e", callback_data="menu:home"))
    return keyboard


def back_to_menu() -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton("\U0001F3E0 \u0413\u043b\u0430\u0432\u043d\u043e\u0435 \u043c\u0435\u043d\u044e", callback_data="menu:home"))
    return keyboard


def start_new_trip(bot: telebot.TeleBot, chat_id: int, telegram_id: int) -> None:
    user_states[telegram_id] = {"step": "origin_country"}
    bot.send_message(chat_id, "\u0418\u0437 \u043a\u0430\u043a\u043e\u0439 \u0441\u0442\u0440\u0430\u043d\u044b \u0432\u044b \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u044f\u0435\u0442\u0435\u0441\u044c? \u041d\u0430\u043f\u0438\u0448\u0438\u0442\u0435 \u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435 \u0441\u0442\u0440\u0430\u043d\u044b.")


def show_balance(bot: telebot.TeleBot, chat_id: int, telegram_id: int) -> None:
    trip = active_trip(telegram_id)
    if not trip:
        bot.send_message(chat_id, "Сначала создайте поездку через главное меню.", reply_markup=main_menu())
        return
    bot.send_message(
        chat_id,
        f"Направление: {country_label(trip['destination_country'])}\n"
        f"Остаток: {money(trip['travel_balance'], trip['travel_currency'])} = "
        f"{money(trip['home_balance'], trip['home_currency'])}\n"
        f"Курс: 1 {trip['home_currency']} = {rate_text(trip['rate'])} {trip['travel_currency']}",
        reply_markup=back_to_menu(),
    )


def show_trips(bot: telebot.TeleBot, chat_id: int, telegram_id: int) -> None:
    with database() as connection:
        rows = connection.execute(
            """SELECT trips.*, users.active_trip_id FROM trips
               JOIN users ON users.telegram_id = trips.owner_id
               WHERE trips.owner_id = ? ORDER BY trips.created_at DESC""",
            (telegram_id,),
        ).fetchall()
    if not rows:
        bot.send_message(chat_id, "Пока нет поездок. Создайте первую через главное меню.", reply_markup=main_menu())
        return
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    for trip in rows:
        marker = "✅ " if trip["id"] == trip["active_trip_id"] else ""
        title = f"{marker}{country_label(trip['destination_country'])} · {trip['travel_currency']}"
        keyboard.add(types.InlineKeyboardButton(title, callback_data=f"trip:switch:{trip['id']}"))
    keyboard.add(types.InlineKeyboardButton("Главное меню", callback_data="menu:home"))
    bot.send_message(chat_id, "Выберите поездку, которую хотите сделать активной:", reply_markup=keyboard)


def show_history(bot: telebot.TeleBot, chat_id: int, telegram_id: int) -> None:
    trip = active_trip(telegram_id)
    if not trip:
        bot.send_message(chat_id, "Сначала создайте поездку через главное меню.", reply_markup=main_menu())
        return
    with database() as connection:
        rows = connection.execute(
            """SELECT travel_amount, home_amount, created_at, category, status FROM expenses
               WHERE trip_id = ? ORDER BY id DESC LIMIT 20""",
            (trip["id"],),
        ).fetchall()
    if not rows:
        bot.send_message(chat_id, "В этой поездке расходов пока нет.", reply_markup=back_to_menu())
        return
    lines = [f"История расходов · {country_label(trip['destination_country'])}"]
    for row in rows:
        date = datetime.fromisoformat(row["created_at"]).strftime("%d.%m %H:%M")
        status_label = "план" if row["status"] == "planned" else "оплачен"
        lines.append(
            f"{date} · {row['category']} · {status_label}: "
            f"{money(row['travel_amount'], trip['travel_currency'])} = "
            f"{money(row['home_amount'], trip['home_currency'])}"
        )
    bot.send_message(chat_id, "\n".join(lines), reply_markup=back_to_menu())


user_states: dict[int, dict] = {}
pending_expenses: dict[int, dict] = {}


def build_bot() -> telebot.TeleBot:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("В .env не задан TELEGRAM_BOT_TOKEN.")
    bot = telebot.TeleBot(TELEGRAM_TOKEN, parse_mode=None, threaded=True)

    @bot.message_handler(commands=["start", "menu"])
    def handle_start(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        bot.send_message(
            message.chat.id,
            "Привет! Я миникошелёк для путешествий. Создайте поездку, "
            "чтобы учитывать расходы и видеть баланс в двух валютах.",
            reply_markup=main_menu(),
        )

    @bot.message_handler(commands=["newtrip"])
    def handle_newtrip(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        start_new_trip(bot, message.chat.id, message.from_user.id)

    @bot.message_handler(commands=["switch"])
    def handle_switch(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        show_trips(bot, message.chat.id, message.from_user.id)

    @bot.message_handler(commands=["balance"])
    def handle_balance(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        show_balance(bot, message.chat.id, message.from_user.id)

    @bot.message_handler(commands=["history"])
    def handle_history(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        show_history(bot, message.chat.id, message.from_user.id)

    @bot.message_handler(commands=["setrate"])
    def handle_setrate(message: types.Message) -> None:
        ensure_user(message.from_user.id)
        trip = active_trip(message.from_user.id)
        if not trip:
            bot.send_message(message.chat.id, "Сначала создайте поездку.", reply_markup=main_menu())
            return
        user_states[message.from_user.id] = {"step": "change_rate"}
        bot.send_message(
            message.chat.id,
            f"Введите новый курс: сколько {trip['travel_currency']} за 1 {trip['home_currency']}?",
        )

    @bot.message_handler(commands=["cancel"])
    def handle_cancel(message: types.Message) -> None:
        user_states.pop(message.from_user.id, None)
        pending_expenses.pop(message.from_user.id, None)
        bot.send_message(message.chat.id, "Текущий ввод отменён.", reply_markup=main_menu())

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callback(call: types.CallbackQuery) -> None:
        telegram_id = call.from_user.id
        ensure_user(telegram_id)
        data = call.data or ""
        try:
            bot.answer_callback_query(call.id)
        except telebot.apihelper.ApiTelegramException as error:
            description = str(error).casefold()
            if "query is too old" in description or "query id is invalid" in description:
                logger.info("Ignoring an expired Telegram callback query")
            else:
                raise

        if data == "menu:home":
            bot.send_message(call.message.chat.id, "Главное меню", reply_markup=main_menu())
        elif data == "menu:new":
            start_new_trip(bot, call.message.chat.id, telegram_id)
        elif data == "menu:expenses":
            if not active_trip(telegram_id):
                bot.send_message(
                    call.message.chat.id,
                    "Сначала создайте поездку — тогда можно будет добавлять расходы.",
                    reply_markup=main_menu(),
                )
                return
            bot.send_message(
                call.message.chat.id,
                "Укажите, какой расход добавить:",
                reply_markup=expense_type_menu(),
            )
        elif data.startswith("expense:types:"):
            expense_type = data.rsplit(":", 1)[-1]
            if expense_type not in ("planned", "incurred"):
                bot.send_message(
                    call.message.chat.id,
                    "Не удалось определить тип расхода. Выберите вариант ещё раз.",
                    reply_markup=main_menu(),
                )
                return
            bot.send_message(
                call.message.chat.id,
                "Выберите категорию расхода:",
                reply_markup=expense_category_menu(expense_type),
            )
        elif data.startswith("expense:category:"):
            parts = data.split(":")
            if len(parts) != 4 or parts[2] not in ("planned", "incurred") or parts[3] not in EXPENSE_CATEGORIES:
                bot.send_message(
                    call.message.chat.id,
                    "Не удалось определить категорию. Выберите её ещё раз.",
                    reply_markup=expense_type_menu(),
                )
                return
            if not active_trip(telegram_id):
                bot.send_message(
                    call.message.chat.id,
                    "Активная поездка не найдена. Создайте или выберите поездку и попробуйте снова.",
                    reply_markup=main_menu(),
                )
                return
            expense_type, category_key = parts[2], parts[3]
            category_label = EXPENSE_CATEGORIES[category_key]
            user_states[telegram_id] = {
                "step": "expense_amount",
                "expense_type": expense_type,
                "expense_category": category_label,
            }
            type_label = "планируемого" if expense_type == "planned" else "понесённого"
            bot.send_message(
                call.message.chat.id,
                f"Введите сумму {type_label} расхода «{category_label}» "
                "в валюте поездки, например 25 или 25.50. Для отмены введите /cancel.",
            )
        elif data == "menu:help":
            bot.send_message(
                call.message.chat.id,
                "Подсказка:\n"
                "• Создайте поездку и укажите валюты и начальный баланс.\n"
                "• В разделе расходов добавляйте планируемые или понесённые расходы.\n"
                "• Понесённый расход уменьшает баланс; планируемый только сохраняется.\n"
                "• Сумму вводите в формате 25.50. Для отмены шага используйте /cancel.",
                reply_markup=main_menu(),
            )
        elif data == "menu:exit":
            user_states.pop(telegram_id, None)
            pending_expenses.pop(telegram_id, None)
            bot.send_message(
                call.message.chat.id,
                "Работа с ботом завершена. Чтобы начать заново, нажмите /start.",
            )
        elif data == "menu:trips":
            show_trips(bot, call.message.chat.id, telegram_id)
        elif data == "menu:balance":
            show_balance(bot, call.message.chat.id, telegram_id)
        elif data == "menu:history":
            show_history(bot, call.message.chat.id, telegram_id)
        elif data == "menu:rate":
            trip = active_trip(telegram_id)
            if not trip:
                bot.send_message(call.message.chat.id, "Сначала создайте поездку.", reply_markup=main_menu())
                return
            user_states[telegram_id] = {"step": "change_rate"}
            bot.send_message(
                call.message.chat.id,
                f"Текущий курс: 1 {trip['home_currency']} = {rate_text(trip['rate'])} "
                f"{trip['travel_currency']}.\nВведите новый курс.",
            )
        elif data.startswith("trip:switch:"):
            try:
                trip_id = int(data.rsplit(":", 1)[1])
            except ValueError:
                bot.send_message(call.message.chat.id, "Не удалось определить поездку.")
                return
            trip = trip_by_id(telegram_id, trip_id)
            if not trip:
                bot.send_message(call.message.chat.id, "Эта поездка не найдена.")
                return
            with database() as connection:
                connection.execute(
                    "UPDATE users SET active_trip_id = ? WHERE telegram_id = ?",
                    (trip_id, telegram_id),
                )
            bot.send_message(
                call.message.chat.id,
                f"Активная поездка: {country_label(trip['destination_country'])}.",
                reply_markup=main_menu(),
            )
        elif data == "trip:rate_yes":
            state = user_states.get(telegram_id)
            if not state or state.get("step") != "confirm_rate":
                bot.send_message(call.message.chat.id, "Этот шаг уже завершён. Начните создание поездки заново.")
                return
            state["manual_rate"] = None
            state["step"] = "initial_amount"
            bot.send_message(
                call.message.chat.id,
                f"Сколько денег у вас есть в домашней валюте {state['home_currency']}?",
            )
        elif data == "trip:rate_no":
            state = user_states.get(telegram_id)
            if not state or state.get("step") != "confirm_rate":
                bot.send_message(call.message.chat.id, "Этот шаг уже завершён.")
                return
            state["step"] = "manual_rate"
            bot.send_message(
                call.message.chat.id,
                f"Введите курс вручную: сколько {state['travel_currency']} дают за 1 {state['home_currency']}?",
            )
        elif data == "expense:yes":
            user_states.pop(telegram_id, None)
            pending = pending_expenses.pop(telegram_id, None)
            if not pending:
                bot.send_message(call.message.chat.id, "Этот расход уже сохранён или отменён.")
                return
            with database() as connection:
                row = connection.execute(
                    "SELECT * FROM trips WHERE id = ? AND owner_id = ?",
                    (pending["trip_id"], telegram_id),
                ).fetchone()
                if not row:
                    bot.send_message(call.message.chat.id, "Поездка не найдена.")
                    return
                connection.execute(
                    """INSERT INTO expenses
                       (trip_id, travel_amount, home_amount, created_at, category, status)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        row["id"],
                        float(pending["travel_amount"]),
                        float(pending["home_amount"]),
                        datetime.now().astimezone().isoformat(timespec="seconds"),
                        pending.get("expense_category", EXPENSE_CATEGORIES["other"]),
                        pending.get("expense_type", "incurred"),
                    ),
                )
                if pending.get("expense_type", "incurred") == "incurred":
                    connection.execute(
                        """UPDATE trips SET travel_balance = travel_balance - ?,
                           home_balance = home_balance - ? WHERE id = ?""",
                        (
                            float(pending["travel_amount"]),
                            float(pending["home_amount"]),
                            row["id"],
                        ),
                    )
                updated = connection.execute(
                    "SELECT * FROM trips WHERE id = ?", (row["id"],)
                ).fetchone()
            expense_result = (
                "Понесённый расход учтён и списан с баланса."
                if pending.get("expense_type", "incurred") == "incurred"
                else "Планируемый расход сохранён. Баланс не изменён."
            )
            bot.send_message(
                call.message.chat.id,
                f"{expense_result}\n"
                f"Остаток: {money(updated['travel_balance'], updated['travel_currency'])} = "
                f"{money(updated['home_balance'], updated['home_currency'])}",
                reply_markup=main_menu(),
            )
        elif data == "expense:no":
            user_states.pop(telegram_id, None)
            pending_expenses.pop(telegram_id, None)
            bot.send_message(call.message.chat.id, "Расход не сохранён.", reply_markup=main_menu())
        else:
            bot.send_message(
                call.message.chat.id,
                "Не удалось выполнить это действие. Откройте меню и выберите нужный пункт ещё раз.",
                reply_markup=main_menu(),
            )

    @bot.message_handler(content_types=["text"])
    def handle_text(message: types.Message) -> None:
        telegram_id = message.from_user.id
        ensure_user(telegram_id)
        text = (message.text or "").strip()
        state = user_states.get(telegram_id)

        if state:
            step = state.get("step")
            if step == "expense_amount":
                amount = parse_amount(text)
                if amount is None or amount <= 0:
                    bot.send_message(
                        message.chat.id,
                        "Введите положительную сумму расхода, например 25 или 25.50. "
                        "Для отмены используйте /cancel.",
                    )
                    return
                trip = active_trip(telegram_id)
                if not trip:
                    user_states.pop(telegram_id, None)
                    bot.send_message(
                        message.chat.id,
                        "Активная поездка не найдена. Создайте или выберите поездку и попробуйте снова.",
                        reply_markup=main_menu(),
                    )
                    return
                home_amount = amount / Decimal(str(trip["rate"]))
                pending_expenses[telegram_id] = {
                    "trip_id": trip["id"],
                    "travel_amount": amount,
                    "home_amount": home_amount,
                    "expense_type": state["expense_type"],
                    "expense_category": state["expense_category"],
                }
                state["step"] = "confirm_expense"
                keyboard = types.InlineKeyboardMarkup(row_width=2)
                keyboard.add(
                    types.InlineKeyboardButton("✅ Подтвердить", callback_data="expense:yes"),
                    types.InlineKeyboardButton("❌ Отмена", callback_data="expense:no"),
                )
                type_label = "Планируемый" if state["expense_type"] == "planned" else "Понесённый"
                bot.send_message(
                    message.chat.id,
                    f"{type_label} расход · {state['expense_category']}\n"
                    f"{money(amount, trip['travel_currency'])} = "
                    f"{money(home_amount, trip['home_currency'])}. Подтвердить?",
                    reply_markup=keyboard,
                )
                return
            if step == "confirm_expense":
                bot.send_message(
                    message.chat.id,
                    "Подтвердите расход кнопкой ниже или отмените его. Чтобы начать заново, используйте /cancel.",
                )
                return
            if step in ("origin_country", "destination_country"):
                currency = lookup_currency(text)
                if not currency:
                    bot.send_message(
                        message.chat.id,
                        "Не удалось определить валюту этой страны. Напишите название страны "
                        "по-русски или по-английски, либо укажите трёхбуквенный код валюты.",
                    )
                    return
                if step == "origin_country":
                    state["origin_country"] = text
                    state["home_currency"] = currency
                    state["step"] = "destination_country"
                    bot.send_message(
                        message.chat.id,
                        f"Страна отправления: {country_label(text)}.\nВ какую страну вы едете?",
                    )
                    return

                state["destination_country"] = text
                state["travel_currency"] = currency
                try:
                    live_rate = convert(Decimal("1"), state["home_currency"], currency)
                except ExchangeRateError as error:
                    bot.send_message(message.chat.id, str(error))
                    return
                if live_rate <= 0:
                    bot.send_message(message.chat.id, "API вернул нулевой курс. Проверьте валютную пару.")
                    return
                state["api_rate"] = live_rate
                state["step"] = "confirm_rate"
                keyboard = types.InlineKeyboardMarkup(row_width=2)
                keyboard.add(
                    types.InlineKeyboardButton("✅ Да", callback_data="trip:rate_yes"),
                    types.InlineKeyboardButton("❌ Нет", callback_data="trip:rate_no"),
                )
                bot.send_message(
                    message.chat.id,
                    f"Страна поездки: {country_label(text)}.\n"
                    f"Текущий курс валюты через exchangerate.host.\n"
                    f"Курс: 1 {state['home_currency']} = {rate_text(live_rate)} {currency}.\n"
                    "Подходит?",
                    reply_markup=keyboard,
                )
                return

            if step in ("manual_rate", "change_rate"):
                new_rate = parse_amount(text)
                if not new_rate:
                    bot.send_message(message.chat.id, "Введите положительный курс валюты, например 12.8.")
                    return
                if step == "manual_rate":
                    state["manual_rate"] = new_rate
                    state["step"] = "initial_amount"
                    bot.send_message(
                        message.chat.id,
                        f"Сколько денег у вас есть в домашней валюте {state['home_currency']}?",
                    )
                else:
                    trip = active_trip(telegram_id)
                    if not trip:
                        user_states.pop(telegram_id, None)
                        bot.send_message(message.chat.id, "Активная поездка не найдена.")
                        return
                    with database() as connection:
                        # The foreign balance stays the same. Its home-currency
                        # equivalent is revalued at the new rate.
                        connection.execute(
                            "UPDATE trips SET rate = ?, home_balance = travel_balance / ? WHERE id = ?",
                            (float(new_rate), float(new_rate), trip["id"]),
                        )
                    user_states.pop(telegram_id, None)
                    bot.send_message(
                        message.chat.id,
                        f"Курс обновлён: 1 {trip['home_currency']} = {rate_text(new_rate)} "
                        f"{trip['travel_currency']}. Баланс пересчитан.",
                        reply_markup=main_menu(),
                    )
                return

            if step == "initial_amount":
                initial_amount = parse_amount(text)
                if not initial_amount:
                    bot.send_message(message.chat.id, "Введите положительную сумму баланса, например 50000.")
                    return
                try:
                    # The live API conversion is performed for the entered
                    # amount. A user-confirmed local rate takes precedence when
                    # one was explicitly supplied.
                    api_amount = convert(
                        initial_amount, state["home_currency"], state["travel_currency"]
                    )
                except ExchangeRateError as error:
                    bot.send_message(message.chat.id, str(error))
                    return
                selected_rate = state.get("manual_rate") or state["api_rate"]
                destination_amount = (
                    initial_amount * selected_rate
                    if state.get("manual_rate") is not None
                    else api_amount
                )
                if destination_amount <= 0:
                    bot.send_message(message.chat.id, "Не удалось определить начальную сумму баланса. Попробуйте ещё раз.")
                    return
                created_at = datetime.now().astimezone().isoformat(timespec="seconds")
                with database() as connection:
                    connection.execute(
                        "INSERT OR IGNORE INTO users (telegram_id) VALUES (?)", (telegram_id,)
                    )
                    cursor = connection.execute(
                        """INSERT INTO trips
                           (owner_id, origin_country, destination_country, home_currency,
                            travel_currency, rate, home_balance, travel_balance, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            telegram_id,
                            state["origin_country"],
                            state["destination_country"],
                            state["home_currency"],
                            state["travel_currency"],
                            float(selected_rate),
                            float(initial_amount),
                            float(destination_amount),
                            created_at,
                        ),
                    )
                    trip_id = cursor.lastrowid
                    connection.execute(
                        "UPDATE users SET active_trip_id = ? WHERE telegram_id = ?",
                        (trip_id, telegram_id),
                    )
                user_states.pop(telegram_id, None)
                bot.send_message(
                    message.chat.id,
                    "Поездка создана и сделана активной.\n"
                    f"Начальный баланс: {money(initial_amount, state['home_currency'])} = "
                    f"{money(destination_amount, state['travel_currency'])}\n"
                    "Домашний и путешественческий балансы настроены.",
                    reply_markup=main_menu(),
                )
                return

        amount = parse_amount(text)
        if amount is None or amount <= 0:
            bot.send_message(
                message.chat.id,
                "Напишите положительную сумму расхода в валюте активной поездки, например 100. "
                "Для отмены текущего ввода используйте /cancel.",
                reply_markup=main_menu(),
            )
            return
        trip = active_trip(telegram_id)
        if not trip:
            bot.send_message(message.chat.id, "Сначала создайте поездку через главное меню.", reply_markup=main_menu())
            return
        home_amount = amount / Decimal(str(trip["rate"]))
        pending_expenses[telegram_id] = {
            "trip_id": trip["id"],
            "travel_amount": amount,
            "home_amount": home_amount,
            "expense_type": "incurred",
            "expense_category": EXPENSE_CATEGORIES["other"],
        }
        keyboard = types.InlineKeyboardMarkup(row_width=2)
        keyboard.add(
            types.InlineKeyboardButton("✅ Да", callback_data="expense:yes"),
            types.InlineKeyboardButton("❌ Нет", callback_data="expense:no"),
        )
        bot.send_message(
            message.chat.id,
            f"{money(amount, trip['travel_currency'])} = "
            f"{money(home_amount, trip['home_currency'])}.\n"
            "Сохранить как расход?",
            reply_markup=keyboard,
        )

    return bot


def main() -> None:
    initialize_database()
    bot = build_bot()
    logger.info("Travel wallet bot is starting")
    bot.infinity_polling(skip_pending=True, timeout=60, long_polling_timeout=30)


if __name__ == "__main__":
    main()
