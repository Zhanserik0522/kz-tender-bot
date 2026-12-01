import hashlib
import hmac
import re
import secrets
import time
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage


SMTP_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_RECIPIENT")


@dataclass(frozen=True)
class EmailDelivery:
    host: str
    port: int
    user: str = field(repr=False)
    password: str = field(repr=False)
    recipient: str = field(repr=False)

    @classmethod
    def from_config(cls, config):
        values = {key: config.get(key, "") for key in SMTP_KEYS}
        if not any(values.values()):
            return None
        if not all(values[key] for key in SMTP_KEYS[:-1]):
            raise ValueError("Заполни SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD.")
        try:
            port = int(values["SMTP_PORT"])
        except ValueError:
            raise ValueError("SMTP_PORT должен быть числом 465 или 587.") from None
        if port not in (465, 587):
            raise ValueError("Укажи SMTP_PORT=465 для TLS или 587 для STARTTLS.")
        for key in ("SMTP_USER", "EMAIL_RECIPIENT"):
            value = values[key]
            if (key == "SMTP_USER" or value) and not valid_address(value):
                raise ValueError(f"Укажи один адрес электронной почты в {key}.")
        return cls(values["SMTP_HOST"], port, values["SMTP_USER"], values["SMTP_PASSWORD"], values["EMAIL_RECIPIENT"])

    def connect(self):
        context = ssl.create_default_context()
        if self.port == 465:
            client = smtplib.SMTP_SSL(self.host, self.port, timeout=12, context=context)
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=12)
        try:
            if self.port == 587:
                client.starttls(context=context)
            client.login(self.user, self.password)
        except (OSError, smtplib.SMTPException):
            client.close()
            raise
        return client

    def send(self, recipient, subject, body):
        message = EmailMessage()
        message["From"] = self.user
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(body)
        client = self.connect()
        try:
            client.send_message(message)
        finally:
            client.close()


def valid_address(address):
    return len(address) <= 254 and re.fullmatch(
        r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@"
        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}",
        address,
    ) is not None


def initialize_email(db, allowed_user, legacy_recipient):
    with db:
        existing_subscriptions = db.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'email_subscriptions'
        """).fetchone()
        db.execute("""
            CREATE TABLE IF NOT EXISTS email_subscriptions (
                chat_id INTEGER PRIMARY KEY,
                recipient TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS email_challenges (
                chat_id INTEGER PRIMARY KEY,
                recipient TEXT NOT NULL,
                digest TEXT NOT NULL,
                expires INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS email_challenge_log (
                chat_id INTEGER NOT NULL,
                recipient TEXT NOT NULL,
                sent_at INTEGER NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS mail_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                recipient TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                expires INTEGER,
                retry_at INTEGER NOT NULL DEFAULT 0
            )
        """)
        if not legacy_recipient:
            return
        owner = db.execute("""
            SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'email_owner'
        """).fetchone()
        owner = db.execute("SELECT chat_id FROM email_owner WHERE slot = 1").fetchone() if owner else None
        if not owner and not existing_subscriptions:
            chats = db.execute("SELECT DISTINCT chat_id FROM filters LIMIT 2").fetchall()
            owner = (allowed_user,) if allowed_user is not None else (chats[0] if len(chats) == 1 else None)
        if not owner or (allowed_user is not None and owner[0] != allowed_user):
            return
        db.execute("INSERT OR IGNORE INTO email_subscriptions VALUES (?, ?)", (owner[0], legacy_recipient))
        old_queue = db.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'email_outbox'
        """).fetchone()
        if old_queue and recipient_for(db, owner[0]) == legacy_recipient:
            db.execute("""
                INSERT INTO mail_queue (chat_id, recipient, subject, body)
                SELECT ?, ?, subject, body FROM email_outbox
            """, (owner[0], legacy_recipient))
            db.execute("DELETE FROM email_outbox")


def recipient_for(db, chat_id):
    row = db.execute("SELECT recipient FROM email_subscriptions WHERE chat_id = ?", (chat_id,)).fetchone()
    return row[0] if row else None


def email_command(db, chat_id, argument):
    now = int(time.time())
    if not argument:
        status = "Почта подключена." if recipient_for(db, chat_id) else "Почта пока не подключена."
        return status + "\nПример подключения: /email name@example.com\nОтключить: /email off"
    with db:
        if argument.lower() == "off":
            db.execute("INSERT OR REPLACE INTO email_subscriptions VALUES (?, NULL)", (chat_id,))
            db.execute("DELETE FROM email_challenges WHERE chat_id = ?", (chat_id,))
            db.execute("DELETE FROM mail_queue WHERE chat_id = ?", (chat_id,))
            return "Почтовые уведомления отключены."
        action, _, value = argument.partition(" ")
        if action.lower() == "confirm":
            row = db.execute("""
                SELECT recipient, digest, expires, attempts FROM email_challenges WHERE chat_id = ?
            """, (chat_id,)).fetchone()
            if not row or row[2] <= now or row[3] >= 5:
                return "Код недействителен. Запроси новый через /email с адресом."
            recipient, digest, _, _ = row
            if not hmac.compare_digest(hashlib.sha256(value.strip().encode()).hexdigest(), digest):
                db.execute("UPDATE email_challenges SET attempts = attempts + 1 WHERE chat_id = ?", (chat_id,))
                return "Неверный код."
            db.execute("INSERT OR REPLACE INTO email_subscriptions VALUES (?, ?)", (chat_id, recipient))
            db.execute("DELETE FROM email_challenges WHERE chat_id = ?", (chat_id,))
            db.execute("DELETE FROM mail_queue WHERE chat_id = ? AND (expires IS NOT NULL OR recipient <> ?)", (chat_id, recipient))
            return "Почта подтверждена. Новые совпадения будут приходить и письмом."

        if not valid_address(argument):
            return "Введи адрес после команды. Пример: /email name@example.com"
        if recipient_for(db, chat_id) == argument:
            return "Этот адрес уже подключён."
        db.execute("DELETE FROM email_challenge_log WHERE sent_at <= ?", (now - 3600,))
        recent = db.execute("""
            SELECT count(*) FROM email_challenge_log
            WHERE sent_at > ? AND (chat_id = ? OR recipient = ?)
        """, (now - 120, chat_id, argument.lower())).fetchone()[0]
        total = db.execute("SELECT count(*) FROM email_challenge_log").fetchone()[0]
        if recent or total >= 20:
            return "Слишком много запросов кода. Попробуй позже."
        code = secrets.token_urlsafe(9)
        digest = hashlib.sha256(code.encode()).hexdigest()
        expires = now + 600
        db.execute("INSERT INTO email_challenge_log VALUES (?, ?, ?)", (chat_id, argument.lower(), now))
        db.execute("""
            INSERT OR REPLACE INTO email_challenges (chat_id, recipient, digest, expires)
            VALUES (?, ?, ?, ?)
        """, (chat_id, argument, digest, expires))
        db.execute("DELETE FROM mail_queue WHERE chat_id = ? AND expires IS NOT NULL", (chat_id,))
        db.execute("""
            INSERT INTO mail_queue (chat_id, recipient, subject, body, expires)
            VALUES (?, ?, ?, ?, ?)
        """, (chat_id, argument, "Подтверждение почты для уведомлений о закупках",
              f"Введи в чате с ботом команду /email confirm {code}\nКод действует 10 минут.", expires))
        return "Код поставлен в очередь. Когда получишь письмо, введи /email confirm КОД."


def queue_email(db, chat_id, source, tender, *, match=None, test=False):
    recipient = recipient_for(db, chat_id)
    if not recipient:
        return
    subject = "Проверка доставки закупок" if test else f"Новая закупка · {source} · {tender.number}"
    lines = [tender.title, f"{source} · № {tender.number}"]
    if match:
        lines.append(f"Фильтр: {match}")
    lines.append(tender.url)
    db.execute("""
        INSERT INTO mail_queue (chat_id, recipient, subject, body) VALUES (?, ?, ?, ?)
    """, (chat_id, recipient, subject, "\n".join(lines)))
