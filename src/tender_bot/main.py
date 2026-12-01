import logging
import os
import re
import smtplib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from html import escape
from pathlib import Path

from .email_delivery import SMTP_KEYS, EmailDelivery, email_command, initialize_email, queue_email
from .search import matches, normalize
from .telegram_api import Telegram, TelegramError
from .tender_sources import (
    INTERVAL, Tender, fetch_sources, initialize_monitor, queue_tenders, tender_card,
    tizilim_search_url,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


COMMANDS = {
    "start": "Начать работу",
    "add": "Добавить ключевую фразу",
    "remove": "Удалить ключевую фразу",
    "list": "Показать фильтры",
    "email": "Настроить почтовые уведомления",
    "latest": "Показать реальные объявления",
    "test": "Проверить уведомление",
    "help": "Показать команды",
}
HELP = (
    "<b>🔎 Мониторинг закупок</b>\n"
    "Tizilim · ETS Tender · Самрук-Казына\n\n"
    "<b>Фильтры</b>\n"
    "/add — добавь после команды слово или фразу, которую хочешь отслеживать.\n"
    "Пример: <code>/add реагент</code>\n"
    "/remove — укажи фразу, которую хочешь удалить.\n"
    "Пример: <code>/remove реагент</code>\n"
    "/list — посмотреть сохранённые фильтры.\n\n"
    "/email — подключить или отключить почту.\n\n"
    "<b>Закупки</b>\n"
    "/latest — последние объявления. Для поиска допиши слово после команды.\n"
    "Пример: <code>/latest реагент</code>\n"
    "/test — отправить пробное уведомление с реальной закупкой."
)


def initialize(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS filters (
                chat_id INTEGER NOT NULL,
                phrase TEXT NOT NULL,
                normalized TEXT NOT NULL,
                PRIMARY KEY (chat_id, normalized)
            )
        """)


def latest_reply(db, query):
    keyword = normalize(query)
    if query and not keyword:
        return "Укажи слово для поиска. Пример — /latest реагент."
    rows = db.execute("""
        SELECT source, number, title, url FROM latest_tenders ORDER BY position, source
    """).fetchall()
    if not rows:
        return "Пока нет загруженных объявлений. Попробуй после следующей проверки площадок."
    cards = []
    sources = set()
    for source, number, title, url in rows:
        if keyword and not matches(title, keyword):
            continue
        if not keyword and source in sources:
            continue
        sources.add(source)
        cards.append(tender_card(source, Tender(number, title[:220], url)))
        if len(cards) == 5:
            break
    if not cards:
        return "В последней загруженной выдаче совпадений нет."
    return "<b>📋 Последняя загруженная выдача</b>\n\n" + "\n\n".join(cards)


def reply(db, chat_id, text, email_enabled=False):
    parts = text.split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return HELP
    command = parts[0].split("@", 1)[0].lower()

    if command == "/email":
        if not email_enabled:
            return "Отправка почты пока не настроена."
        return email_command(db, chat_id, parts[1].strip() if len(parts) == 2 else "")

    if command == "/latest":
        return latest_reply(db, parts[1] if len(parts) == 2 else "")

    if command in ("/add", "/remove"):
        phrase = " ".join(parts[1].split()) if len(parts) == 2 else ""
        normalized = normalize(phrase)
        if not normalized or len(phrase) > 80:
            return f"Укажи ключевую фразу до 80 символов. Пример — {command} реагенты."
        with db:
            if command == "/remove":
                result = db.execute(
                    "DELETE FROM filters WHERE chat_id = ? AND normalized = ?",
                    (chat_id, normalized),
                )
                return "Фильтр удалён." if result.rowcount else "Такого фильтра нет."
            count = db.execute(
                "SELECT count(*) FROM filters WHERE chat_id = ?", (chat_id,)
            ).fetchone()[0]
            if count >= 30:
                return "Достигнут лимит в 30 фильтров. Удали один через /remove."
            result = db.execute(
                "INSERT OR IGNORE INTO filters VALUES (?, ?, ?)",
                (chat_id, phrase, normalized),
            )
            return "Фильтр добавлен." if result.rowcount else "Такой фильтр уже есть."

    if command == "/list":
        filters = db.execute(
            "SELECT phrase FROM filters WHERE chat_id = ? ORDER BY phrase", (chat_id,)
        ).fetchall()
        if not filters:
            return "Фильтров пока нет. Добавь первый через /add реагент."
        return "<b>🔔 Твои фильтры</b>\n" + "\n".join(f"• {escape(phrase)}" for phrase, in filters)

    if command == "/test":
        row = db.execute("""
            SELECT source, number, title, url FROM latest_tenders ORDER BY position, source LIMIT 1
        """).fetchone()
        if not row:
            return "Выдача ещё не загружена. Попробуй /test после первого обхода."
        source, number, title, url = row
        message = (
            "<b>🧪 Проверка доставки</b>\n"
            "Реальная закупка из загруженной выдачи\n\n"
            + tender_card(source, Tender(number, title, url))
        )
        with db:
            db.execute(
                "INSERT INTO tender_outbox (chat_id, text, html) VALUES (?, ?, 1)",
                (chat_id, message),
            )
            if email_enabled:
                if source == "Tizilim":
                    url = tizilim_search_url(number)
                queue_email(db, chat_id, source, Tender(number, title, url), test=True)
        return None

    return HELP


def deliver_tenders(api, db, allowed_user):
    rows = db.execute(
        "SELECT id, chat_id, text, html FROM tender_outbox ORDER BY id LIMIT 20"
    ).fetchall()
    for item_id, chat_id, message, html in rows:
        if allowed_user is None or chat_id == allowed_user:
            try:
                send_message(api, chat_id, message, html)
                logging.info("Уведомление отправлено (запись очереди %s).", item_id)
            except TelegramError as error:
                if error.code not in (400, 403):
                    raise
                logging.warning("Уведомление не доставлено. %s", error)
        with db:
            db.execute("DELETE FROM tender_outbox WHERE id = ?", (item_id,))


def send_message(api, chat_id, message, html):
    options = {"parse_mode": "HTML"} if html else {}
    api.call(
        "sendMessage", chat_id=chat_id, text=message,
        link_preview_options={"is_disabled": True}, **options,
    )


def poll(api, db, allowed_user, worker, email=None):
    offset = 0
    next_scan = 0
    scan = None
    mail = None
    while True:
        try:
            if scan is not None and scan.done():
                for name, tenders in scan.result():
                    queue_tenders(db, name, tenders, matches, allowed_user, email is not None)
                    logging.info("%s — получено закупок: %d", name, len(tenders))
                scan = None
                next_scan = time.monotonic() + INTERVAL
            if scan is None and time.monotonic() >= next_scan:
                scan = worker.submit(fetch_sources)
            deliver_tenders(api, db, allowed_user)
            if mail is not None and mail[1].done():
                item_id, future = mail
                try:
                    future.result()
                except (OSError, smtplib.SMTPException) as error:
                    code = getattr(error, "smtp_code", 0)
                    if isinstance(error, smtplib.SMTPRecipientsRefused):
                        code = next(iter(error.recipients.values()))[0]
                    with db:
                        if code in (550, 551, 553):
                            db.execute("DELETE FROM mail_queue WHERE id = ?", (item_id,))
                            logging.warning("SMTP отклонил письмо (код %s).", code)
                        else:
                            db.execute(
                                "UPDATE mail_queue SET retry_at = ? WHERE id = ?",
                                (int(time.time()) + 60, item_id),
                            )
                            logging.warning("Письмо не отправлено (%s). Повтор через минуту.", type(error).__name__)
                else:
                    with db:
                        db.execute("DELETE FROM mail_queue WHERE id = ?", (item_id,))
                    logging.info("Письмо отправлено (запись очереди %s).", item_id)
                mail = None
            if email is not None and mail is None:
                now = int(time.time())
                with db:
                    db.execute("DELETE FROM mail_queue WHERE expires <= ?", (now,))
                item = db.execute("""
                    SELECT id, recipient, subject, body FROM mail_queue
                    WHERE retry_at <= ? AND (? IS NULL OR chat_id = ?)
                    ORDER BY expires IS NULL, id LIMIT 1
                """, (now, allowed_user, allowed_user)).fetchone()
                if item:
                    item_id, recipient, subject, body = item
                    mail = (item_id, worker.submit(email.send, recipient, subject, body))
            updates = api.call("getUpdates", offset=offset, timeout=5 if scan or mail else 25, allowed_updates=["message"])
            for update in updates:
                message = update.get("message", {})
                chat = message.get("chat", {})
                text = message.get("text")
                if chat.get("type") == "private" and text:
                    if allowed_user is None or chat["id"] == allowed_user:
                        answer = reply(db, chat["id"], text, email is not None)
                        try:
                            if answer is not None:
                                send_message(api, chat["id"], answer, html=True)
                        except TelegramError as error:
                            if error.code not in (400, 403):
                                raise
                            logging.warning("Сообщение не доставлено. %s", error)
                offset = update["update_id"] + 1
        except TelegramError as error:
            if error.code in (401, 404, 409):
                raise
            logging.warning("%s. Повторяем запрос.", error)
            time.sleep(max(3, error.retry_after))


def load_config():
    config = {}
    env_path = (PROJECT_ROOT / ".env")
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            if line.lstrip().startswith("#"):
                continue
            name, separator, value = line.partition("=")
            name = name.strip()
            if separator and name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", *SMTP_KEYS):
                value = value.strip()
                if len(value) > 1 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                config[name] = value
    config.update(os.environ)
    return config


def main():
    config = load_config()
    token = config.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Укажи токен BotFather в параметре TELEGRAM_BOT_TOKEN в файле .env.")
    user_id = config.get("TELEGRAM_USER_ID", "").strip()
    if user_id and (not user_id.isascii() or not user_id.isdigit() or int(user_id) == 0):
        raise SystemExit("TELEGRAM_USER_ID должен быть положительным числом.")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        email = EmailDelivery.from_config(config)
    except ValueError as error:
        logging.warning("Почта отключена: %s", error)
        email = None
    allowed_user = int(user_id) if user_id else None
    api = Telegram(token)
    try:
        for attempt in range(3):
            try:
                bot = api.call("getMe")
                break
            except TelegramError as error:
                if error.code not in (0, 429, 500, 502, 503, 504) or attempt == 2:
                    raise
                logging.warning("%s. Повторяем подключение.", error)
                time.sleep(max(3, error.retry_after))
        api.call(
            "setMyCommands",
            commands=[{"command": name, "description": label} for name, label in COMMANDS.items()],
        )
        with closing(sqlite3.connect((PROJECT_ROOT / "filters.sqlite3"))) as db:
            initialize(db)
            initialize_monitor(db)
            logging.info("Бот @%s запущен.", bot["username"])
            if email is not None:
                initialize_email(db, allowed_user, email.recipient)
                logging.info("Почтовые уведомления включены.")
            with ThreadPoolExecutor(max_workers=2 if email is not None else 1) as worker:
                poll(api, db, allowed_user, worker, email)
    except TelegramError as error:
        raise SystemExit(str(error)) from None
    except KeyboardInterrupt:
        logging.info("Бот остановлен.")
