"""Telegram AI assistant starter for a Wildberries seller."""

from __future__ import annotations

import json
import hashlib
import logging
import os
import asyncio
import sqlite3
from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from openai import OpenAI
from fastapi import FastAPI, HTTPException, Request
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from wb_api import WBError, execute_read_tool

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wb_agent")

DB_PATH = Path(os.getenv("DATABASE_PATH", "data/agent.sqlite3"))
MODEL = os.getenv("OPENAI_MODEL", "gpt-5-mini")
MAX_HISTORY = 12

SYSTEM_PROMPT = """Ты — личный ИИ-помощник продавца Wildberries и общаешься на русском.
Понимай обычные поручения, помогай с карточками, покупателями, заказами, остатками,
поставками, ценами, скидками, акциями, календарём и аналитикой. Сейчас подключены
инструменты памяти, чтения карточек и новых FBS-заказов. Не утверждай, что изменил
данные Wildberries. Если для задачи нет подключённого инструмента, подготовь план,
черновик или список нужных данных и честно скажи, чего не хватает.
Запоминай только те правила, которые пользователь явно просит запомнить. Перед любым
будущим действием, меняющим кабинет (цены, скидки, участие в акциях, поставки,
публикация карточек), приложение должно запросить подтверждение пользователя.
Не проси присылать токены, пароли или коды подтверждения в чат."""


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, store_no INTEGER NOT NULL DEFAULT 1, role TEXT NOT NULL,
            content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("""CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, store_no INTEGER NOT NULL DEFAULT 1, rule TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        con.execute("""CREATE TABLE IF NOT EXISTS chat_state (
            chat_id INTEGER PRIMARY KEY, store_no INTEGER NOT NULL DEFAULT 1)""")
        for table in ("messages", "rules"):
            columns = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
            if "store_no" not in columns:
                con.execute(f"ALTER TABLE {table} ADD COLUMN store_no INTEGER NOT NULL DEFAULT 1")


def active_store(chat_id: int) -> int:
    with db() as con:
        row = con.execute("SELECT store_no FROM chat_state WHERE chat_id=?", (chat_id,)).fetchone()
    return int(row["store_no"]) if row else 1


def select_store(chat_id: int, store_no: int) -> None:
    with db() as con:
        con.execute("INSERT INTO chat_state(chat_id,store_no) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET store_no=excluded.store_no",
                    (chat_id, store_no))


def store_name(store_no: int) -> str:
    return os.getenv(f"WB_STORE_{store_no}_NAME", f"Магазин {store_no}").strip()


def save_message(chat_id: int, store_no: int, role: str, content: str) -> None:
    with db() as con:
        con.execute("INSERT INTO messages(chat_id,store_no,role,content) VALUES(?,?,?,?)", (chat_id, store_no, role, content))
        con.execute("""DELETE FROM messages WHERE chat_id=? AND store_no=? AND id NOT IN
            (SELECT id FROM messages WHERE chat_id=? AND store_no=? ORDER BY id DESC LIMIT ?)""",
                    (chat_id, store_no, chat_id, store_no, MAX_HISTORY))


def history(chat_id: int, store_no: int) -> list[dict[str, str]]:
    with db() as con:
        rows = con.execute("SELECT role,content FROM messages WHERE chat_id=? AND store_no=? ORDER BY id", (chat_id, store_no)).fetchall()
    return [dict(role=r["role"], content=r["content"]) for r in rows]


def rules_text(chat_id: int, store_no: int) -> str:
    with db() as con:
        rows = con.execute("SELECT id,rule FROM rules WHERE chat_id=? AND store_no=? ORDER BY id", (chat_id, store_no)).fetchall()
    return "\n".join(f"{r['id']}. {r['rule']}" for r in rows) if rows else "Правил пока нет."


def authorized(update: Update) -> bool:
    allowed = {value.strip() for value in os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").split(",") if value.strip()}
    user = update.effective_user
    chat = update.effective_chat
    return bool(user and chat and chat.type == "private" and str(user.id) in allowed)


def run_tool(chat_id: int, store_no: int, name: str, args: dict[str, Any]) -> str:
    if name == "remember_rule":
        rule = str(args.get("rule", "")).strip()
        if not rule or len(rule) > 1000:
            return "Правило пустое или слишком длинное; не сохранено."
        with db() as con:
            con.execute("INSERT INTO rules(chat_id,store_no,rule) VALUES(?,?,?)", (chat_id, store_no, rule))
        return f"Запомнил правило: {rule}"
    if name == "list_rules":
        return rules_text(chat_id, store_no)
    if name == "forget_rule":
        rule_id = int(args.get("rule_id", 0))
        with db() as con:
            cur = con.execute("DELETE FROM rules WHERE chat_id=? AND store_no=? AND id=?", (chat_id, store_no, rule_id))
        return "Правило удалено." if cur.rowcount else "Правило с таким номером не найдено."
    raise ValueError(f"Unknown tool: {name}")


TOOLS = [
    {"type": "function", "name": "remember_rule", "description": "Сохранить правило или исключение, которое пользователь явно попросил запомнить.",
     "parameters": {"type": "object", "properties": {"rule": {"type": "string"}}, "required": ["rule"], "additionalProperties": False}},
    {"type": "function", "name": "list_rules", "description": "Показать сохранённые правила пользователя.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "function", "name": "forget_rule", "description": "Удалить правило по его номеру из списка.",
     "parameters": {"type": "object", "properties": {"rule_id": {"type": "integer"}}, "required": ["rule_id"], "additionalProperties": False}},
    {"type": "function", "name": "wb_get_product_cards", "description": "Прочитать страницу карточек продавца WB. Для следующей страницы можно передать курсор из прошлого ответа. Только чтение.",
     "parameters": {"type": "object", "properties": {"cursor_updated_at": {"type": "string"}, "cursor_nmid": {"type": "integer"}}, "additionalProperties": False}},
    {"type": "function", "name": "wb_get_new_fbs_orders", "description": "Получить новые сборочные задания FBS из WB. Только чтение.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
]


def ask_agent(chat_id: int, store_no: int, user_text: str) -> str:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return "Агент пока не подключён к ИИ: добавь OPENAI_API_KEY в файл .env по инструкции в README.md."
    client = OpenAI(api_key=api_key)
    prompt = f"{SYSTEM_PROMPT}\n\nАктивный магазин: {store_name(store_no)} (номер {store_no}). Все операции WB выполняй только для него.\nСохранённые правила этого магазина:\n{rules_text(chat_id, store_no)}"
    response = client.responses.create(model=MODEL, instructions=prompt, input=history(chat_id, store_no) + [{"role": "user", "content": user_text}], tools=TOOLS)
    for _ in range(5):
        calls = [item for item in response.output if getattr(item, "type", None) == "function_call"]
        if not calls:
            answer = response.output_text.strip() or "Не получилось подготовить ответ. Попробуй переформулировать поручение."
            save_message(chat_id, store_no, "user", user_text)
            save_message(chat_id, store_no, "assistant", answer)
            return answer
        outputs = []
        for call in calls:
            args = json.loads(call.arguments or "{}")
            if call.name.startswith("wb_"):
                try:
                    result = execute_read_tool(call.name, args, store_no)
                except WBError as exc:
                    result = str(exc)
            else:
                result = run_tool(chat_id, store_no, call.name, args)
            outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": result})
        response = client.responses.create(model=MODEL, instructions=prompt, previous_response_id=response.id, input=outputs, tools=TOOLS)
    return "Я остановил слишком длинную цепочку действий. Сформулируй задачу короче."


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("Доступ пока не настроен. Отправь /id и добавь свой ID в TELEGRAM_ALLOWED_USER_IDS в .env.")
        return
    await update.message.reply_text(f"Привет! Я помощник продавца Wildberries. Сейчас выбран магазин: {store_name(active_store(update.effective_chat.id))}. Напиши задачу или открой /help.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("Сначала настрой доступ командой /id.")
        return
    await update.message.reply_text("Команды:\n/shops — список трёх магазинов и подключений\n/shop 2 — переключиться на магазин 2\n/rules — правила активного магазина\n\nПодключены только чтение карточек и новых FBS-заказов. Изменения в кабинете пока не выполняются.")


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("Сначала настрой доступ командой /id.")
        return
    store_no = active_store(update.effective_chat.id)
    await update.message.reply_text(f"Правила для {store_name(store_no)}:\n{rules_text(update.effective_chat.id, store_no)}")


async def shops_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("Сначала настрой доступ командой /id.")
        return
    selected = active_store(update.effective_chat.id)
    lines = []
    for number in range(1, 4):
        name = store_name(number)
        content = "карточки подключены" if os.getenv(f"WB_STORE_{number}_CONTENT_TOKEN", "").strip() else "нет токена карточек"
        market = "FBS-заказы подключены" if os.getenv(f"WB_STORE_{number}_MARKETPLACE_TOKEN", "").strip() else "нет токена заказов"
        marker = " ← выбран" if number == selected else ""
        lines.append(f"{number}. {name}: {content}, {market}{marker}")
    await update.message.reply_text("Магазины:\n" + "\n".join(lines))


async def shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("Сначала настрой доступ командой /id.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Напиши номер магазина, например: /shop 2")
        return
    number = int(context.args[0])
    if number not in (1, 2, 3):
        await update.message.reply_text("Номер магазина должен быть от 1 до 3.")
        return
    select_store(update.effective_chat.id, number)
    await update.message.reply_text(f"Выбран {store_name(number)}. История и правила ведутся отдельно для каждого магазина.")


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}. Добавь его в TELEGRAM_ALLOWED_USER_IDS в .env: TELEGRAM_ALLOWED_USER_IDS={update.effective_user.id}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.effective_message.reply_text("Доступ не настроен. Отправь /id, затем добавь свой ID в TELEGRAM_ALLOWED_USER_IDS в .env.")
        return
    message = update.effective_message
    if not message or not message.text:
        return
    try:
        answer = await asyncio.get_running_loop().run_in_executor(
            None, ask_agent, update.effective_chat.id, active_store(update.effective_chat.id), message.text)
    except Exception:
        log.exception("Agent request failed")
        answer = "Не получилось обработать запрос. Проверь подключение и настройки, затем попробуй ещё раз."
    await message.reply_text(answer[:4000])


@asynccontextmanager
async def lifespan(web_app: FastAPI):
    init_db()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_app = None
    polling = False
    if token:
        telegram_app = Application.builder().token(token).build()
        telegram_app.add_handler(CommandHandler("start", start))
        telegram_app.add_handler(CommandHandler("help", help_command))
        telegram_app.add_handler(CommandHandler("rules", rules_command))
        telegram_app.add_handler(CommandHandler("shops", shops_command))
        telegram_app.add_handler(CommandHandler("shop", shop_command))
        telegram_app.add_handler(CommandHandler("id", id_command))
        telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
        await telegram_app.initialize()
        await telegram_app.start()
        external_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        if external_url:
            secret = hashlib.sha256(f"telegram-webhook:{token}".encode()).hexdigest()
            await telegram_app.bot.set_webhook(
                url=f"{external_url}/telegram-webhook", secret_token=secret
            )
            web_app.state.webhook_secret = secret
        else:
            await telegram_app.updater.start_polling()
            polling = True
    web_app.state.telegram_app = telegram_app
    web_app.state.polling = polling
    try:
        yield
    finally:
        if telegram_app:
            if polling and telegram_app.updater:
                await telegram_app.updater.stop()
            await telegram_app.stop()
            await telegram_app.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def home() -> dict[str, str]:
    configured = bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    return {
        "service": "WB AI Agent",
        "status": "ready" if configured else "waiting_for_telegram_token",
        "message": "Бот настроен." if configured else "Добавь токен Telegram в переменные окружения Render.",
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    telegram_app = request.app.state.telegram_app
    if not telegram_app:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")
    expected = getattr(request.app.state, "webhook_secret", "")
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected or received != expected:
        raise HTTPException(status_code=403, detail="Forbidden")
    update = Update.de_json(await request.json(), telegram_app.bot)
    await telegram_app.process_update(update)
    return {"ok": True}


if __name__ == "__main__":
    main()

