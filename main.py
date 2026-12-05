import hashlib
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("feedback-bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
DB_PATH = os.environ.get("DB_PATH", "feedback.db")

WEBHOOK_SECRET = (
    hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()[:32] if BOT_TOKEN else ""
)


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS message_map (
                admin_msg_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS banned_users (
                user_id INTEGER PRIMARY KEY
            )
            """
        )
        conn.commit()


def save_mapping(
    admin_msg_id: int, user_id: int, username: str, full_name: str
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO message_map (admin_msg_id, user_id, username, full_name)
            VALUES (?, ?, ?, ?)
            """,
            (admin_msg_id, user_id, username, full_name),
        )
        conn.commit()


def get_user_by_admin_msg(admin_msg_id: int) -> tuple[int, str, str] | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id, username, full_name FROM message_map WHERE admin_msg_id = ?",
            (admin_msg_id,),
        ).fetchone()
    return row if row else None


def is_banned(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM banned_users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row is not None


def set_ban(user_id: int, banned: bool) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        if banned:
            conn.execute(
                "INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)",
                (user_id,),
            )
        else:
            conn.execute(
                "DELETE FROM banned_users WHERE user_id = ?",
                (user_id,),
            )
        conn.commit()


async def tg_request(
    client: httpx.AsyncClient, method: str, payload: dict[str, Any]
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    response = await client.post(url, json=payload, timeout=15.0)
    data = response.json()
    if not data.get("ok"):
        logger.error("Telegram API error on %s: %s", method, data)
    return data


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    client = httpx.AsyncClient()
    app.state.http = client

    if BOT_TOKEN and RENDER_EXTERNAL_URL:
        webhook_url = f"{RENDER_EXTERNAL_URL.rstrip('/')}/webhook"
        try:
            res = await tg_request(
                client,
                "setWebhook",
                {
                    "url": webhook_url,
                    "secret_token": WEBHOOK_SECRET,
                    "allowed_updates": ["message"],
                },
            )
            logger.info("Webhook setup result: %s", res)
        except Exception as exc:
            logger.exception("Failed to set webhook: %s", exc)
    else:
        logger.warning(
            "Skipping setWebhook: BOT_TOKEN or RENDER_EXTERNAL_URL is not set."
        )

    yield

    await client.aclose()


app = FastAPI(title="Telegram Feedback Bot", lifespan=lifespan)


@app.get("/")
async def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


async def handle_admin_message(
    client: httpx.AsyncClient, message: dict[str, Any]
) -> None:
    reply = message.get("reply_to_message")
    text = (message.get("text") or "").strip()

    if not reply:
        if text in ("/start", "/help"):
            await tg_request(
                client,
                "sendMessage",
                {
                    "chat_id": ADMIN_CHAT_ID,
                    "text": (
                        "Вы администратор бота обратной связи.\n"
                        "Чтобы ответить пользователю, сделайте Reply на его пересланное сообщение.\n"
                        "Команды в Reply: /info, /ban, /unban."
                    ),
                },
            )
        return

    replied_id = reply.get("message_id")
    user_info = get_user_by_admin_msg(replied_id)
    if not user_info:
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": ADMIN_CHAT_ID,
                "text": "Не удалось найти отправителя для этого сообщения.",
                "reply_to_message_id": message["message_id"],
            },
        )
        return

    user_id, username, full_name = user_info

    if text == "/info":
        uname = f"@{username}" if username else "нет"
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": ADMIN_CHAT_ID,
                "text": (
                    f"Пользователь: {full_name}\n"
                    f"Username: {uname}\n"
                    f"ID: {user_id}\n"
                    f"Заблокирован: {'да' if is_banned(user_id) else 'нет'}"
                ),
                "reply_to_message_id": message["message_id"],
            },
        )
        return

    if text == "/ban":
        set_ban(user_id, True)
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": ADMIN_CHAT_ID,
                "text": f"Пользователь {user_id} заблокирован.",
                "reply_to_message_id": message["message_id"],
            },
        )
        return

    if text == "/unban":
        set_ban(user_id, False)
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": ADMIN_CHAT_ID,
                "text": f"Пользователь {user_id} разблокирован.",
                "reply_to_message_id": message["message_id"],
            },
        )
        return

    res = await tg_request(
        client,
        "copyMessage",
        {
            "chat_id": user_id,
            "from_chat_id": ADMIN_CHAT_ID,
            "message_id": message["message_id"],
        },
    )
    if not res.get("ok"):
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": ADMIN_CHAT_ID,
                "text": "Не удалось доставить ответ (возможно, пользователь заблокировал бота).",
                "reply_to_message_id": message["message_id"],
            },
        )


async def handle_user_message(
    client: httpx.AsyncClient, message: dict[str, Any]
) -> None:
    chat = message.get("chat", {})
    if chat.get("type") != "private":
        return

    user = message.get("from", {})
    user_id = user.get("id")
    if not user_id:
        return

    if is_banned(user_id):
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": user_id,
                "text": "Вы заблокированы и не можете отправлять сообщения.",
            },
        )
        return

    text = (message.get("text") or "").strip()
    if text == "/start":
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": user_id,
                "text": "Здравствуйте! Напишите ваше сообщение, и я передам его администратору.",
            },
        )
        return

    res = await tg_request(
        client,
        "forwardMessage",
        {
            "chat_id": ADMIN_CHAT_ID,
            "from_chat_id": user_id,
            "message_id": message["message_id"],
        },
    )

    if res.get("ok") and res.get("result"):
        admin_msg_id = res["result"]["message_id"]
        username = user.get("username") or ""
        first_name = user.get("first_name") or ""
        last_name = user.get("last_name") or ""
        full_name = f"{first_name} {last_name}".strip() or "Без имени"
        save_mapping(admin_msg_id, user_id, username, full_name)

        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": user_id,
                "text": "Сообщение отправлено. Ожидайте ответа.",
                "reply_to_message_id": message["message_id"],
            },
        )
    else:
        await tg_request(
            client,
            "sendMessage",
            {
                "chat_id": user_id,
                "text": "Не удалось отправить сообщение. Попробуйте позже.",
            },
        )


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    if not BOT_TOKEN or not ADMIN_CHAT_ID:
        raise HTTPException(status_code=500, detail="Bot is not configured")

    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid secret token")

    update = await request.json()
    message = update.get("message")
    if not message:
        return {"ok": True}

    client: httpx.AsyncClient = request.app.state.http
    chat_id = str(message.get("chat", {}).get("id", ""))

    try:
        if chat_id == ADMIN_CHAT_ID:
            await handle_admin_message(client, message)
        else:
            await handle_user_message(client, message)
    except Exception as exc:
        logger.exception("Error handling update: %s", exc)

    return {"ok": True}