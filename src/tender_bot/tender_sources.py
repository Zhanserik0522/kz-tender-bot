import json
import logging
import re
import subprocess
from html import escape
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urljoin
from urllib.request import urlopen

from .email_delivery import queue_email

TIZILIM = "https://public.tizilim.gov.kz/ru/common/tender"
ETS = "https://www.ets-tender.kz/market/"
SAMRUK = "https://zakup.sk.kz/#/ext?tabs=lot&adst=PUBLISHED&lst=PUBLISHED&page=1"
INTERVAL = 300


@dataclass
class Tender:
    number: str
    title: str
    url: str


def tizilim():
    url = "https://api.tizilim.gov.kz/api/public/tenders?page=1&per_page=100"
    with urlopen(url, timeout=15) as response:
        rows = json.load(response)["data"]
    now = datetime.now(timezone.utc)
    tenders = []
    for row in rows:
        deadline = row.get("end_date")
        status = (row.get("status") or {}).get("name_en")
        title = row.get("name_ru") or row.get("name_kz")
        if title and status == "Published" and deadline and datetime.fromisoformat(deadline) > now:
            tenders.append(Tender(row["number"], title, TIZILIM))
    return tenders


class ETSListing(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tenders = []
        self.anchor = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self.anchor = re.fullmatch(r"(/market/[^/]+/tender-(\d+)/)(?:#.*)?", href)
            self.parts = []

    def handle_data(self, data):
        if self.anchor:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor:
            path, number = self.anchor.groups()
            title = " ".join(" ".join(self.parts).split())
            if title and not path.startswith("/market/zakrytaia-protsedura"):
                self.tenders.append(Tender(number, title, urljoin(ETS, path)))
            self.anchor = None


def ets():
    tenders = {}
    for offset in (0, 20, 40):
        try:
            with urlopen(f"{ETS}?from={offset}", timeout=15) as response:
                listing = ETSListing()
                listing.feed(response.read().decode("utf-8"))
            if not listing.tenders:
                raise ValueError("не найдены карточки в каталоге")
        except (OSError, ValueError) as error:
            if offset == 0:
                raise
            logging.warning("ETS Tender — страница с позиции %d недоступна. %s", offset, error)
            continue
        for tender in listing.tenders:
            tenders.setdefault(tender.number, tender)
    return sorted(tenders.values(), key=lambda tender: int(tender.number), reverse=True)


def samruk_lot_url(number):
    return SAMRUK.replace("#/ext?", f"#/ext(popup:item/{number}/lot)?", 1)


def samruk():
    helper = Path(__file__).with_name("samruk.cjs")
    try:
        result = subprocess.run(
            ["node", str(helper), SAMRUK],
            capture_output=True, encoding="utf-8", timeout=110,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise OSError("для браузерного поиска нужен Node.js") from None
    except subprocess.TimeoutExpired:
        raise OSError("истекло время ожидания браузерной выдачи") from None
    if result.returncode:
        raise OSError(result.stderr.strip() or "не удалось прочитать выдачу в Edge")
    rows = json.loads(result.stdout)

    tenders = []
    for row in rows:
        number = re.fullmatch(r"№\s*(\d+)", row.get("number") or "")
        title = row.get("title")
        if number and title:
            tenders.append(Tender(number[1], title, samruk_lot_url(number[1])))
    if not tenders:
        raise ValueError("карточки лотов не содержат номера и названия")
    return tenders


SOURCES = {"Tizilim": tizilim, "ETS Tender": ets, "Самрук-Казына": samruk}


def initialize_monitor(db):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS initialized_sources (source TEXT PRIMARY KEY)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS latest_tenders (
                source TEXT NOT NULL,
                position INTEGER NOT NULL,
                number TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                PRIMARY KEY (source, position)
            )
        """)
        for position, number in db.execute(
            "SELECT position, number FROM latest_tenders WHERE source = ? AND url = ?",
            ("Самрук-Казына", SAMRUK),
        ).fetchall():
            if re.fullmatch(r"\d+", number):
                db.execute(
                    "UPDATE latest_tenders SET url = ? WHERE source = ? AND position = ?",
                    (samruk_lot_url(number), "Самрук-Казына", position),
                )
        db.execute("""
            CREATE TABLE IF NOT EXISTS seen_tenders (
                source TEXT NOT NULL,
                number TEXT NOT NULL,
                PRIMARY KEY (source, number)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS tender_outbox (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL
            )
        """)
        columns = {column[1] for column in db.execute("PRAGMA table_info(tender_outbox)")}
        if "html" not in columns:
            db.execute("ALTER TABLE tender_outbox ADD COLUMN html INTEGER NOT NULL DEFAULT 0")


def tizilim_search_url(number):
    return f"{TIZILIM}?search={quote(number, safe='')}&start&end&company_id"


def tender_card(source, tender, match=None):
    url = tender.url
    link = "Открыть карточку"
    if source == "Tizilim" and url == TIZILIM:
        url = tizilim_search_url(tender.number)
        link = "Поиск закупки в Tizilim"
    lines = [
        f"<b>{escape(tender.title[:420])}</b>",
        f"{escape(source)} · № <code>{escape(tender.number)}</code>",
    ]
    if match:
        lines.append(f"Фильтр · {escape(match)}")
    lines.append(f'<a href="{escape(url, quote=True)}">{link}</a>')
    if source == "Tizilim" and tender.url == TIZILIM:
        suffix = tender.number.rsplit("-", 1)[-1]
        lines.append(
            f"Если нужной закупки нет в выдаче, введи <code>{escape(suffix)}</code> "
            "в поиск и нажми Enter. Для просмотра карточки нужен вход в Tizilim."
        )
    return "\n".join(lines)


def queue_tenders(db, name, tenders, matches, allowed_user, email_enabled=False):
    filters = {}
    for chat_id, phrase, key in db.execute("SELECT chat_id, phrase, normalized FROM filters"):
        if allowed_user is None or chat_id == allowed_user:
            filters.setdefault(chat_id, []).append((phrase, key))
    with db:
        db.execute("DELETE FROM latest_tenders WHERE source = ?", (name,))
        db.executemany(
            "INSERT INTO latest_tenders VALUES (?, ?, ?, ?, ?)",
            ((name, index, tender.number, tender.title, tender.url)
             for index, tender in enumerate(tenders)),
        )
        baseline = f"{name}:expanded"
        initial = db.execute(
            "INSERT OR IGNORE INTO initialized_sources VALUES (?)", (baseline,)
        ).rowcount
        for tender in tenders:
            new = db.execute(
                "INSERT OR IGNORE INTO seen_tenders VALUES (?, ?)", (name, tender.number)
            ).rowcount
            if initial or not new:
                continue
            for chat_id, keywords in filters.items():
                match = next((phrase for phrase, key in keywords if matches(tender.title, key)), None)
                if match:
                    message = "<b>🔔 Новая закупка</b>\n\n" + tender_card(name, tender, match)
                    db.execute(
                        "INSERT INTO tender_outbox (chat_id, text, html) VALUES (?, ?, 1)",
                        (chat_id, message),
                    )
                    if email_enabled:
                        url = tizilim_search_url(tender.number) if name == "Tizilim" else tender.url
                        queue_email(db, chat_id, name, Tender(tender.number, tender.title, url), match=match)


def fetch_sources():
    batches = []
    for name, fetch in SOURCES.items():
        try:
            tenders = fetch()
        except (OSError, ValueError, KeyError, TypeError) as error:
            logging.warning("Не удалось проверить %s. %s", name, error)
            continue
        batches.append((name, tenders))
    return batches
