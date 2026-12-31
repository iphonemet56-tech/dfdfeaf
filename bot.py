import asyncio
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Iterator
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from bs4 import BeautifulSoup, NavigableString, Tag

from config import BOT_TOKEN, CHANNEL_PREVIEW_URL, DATABASE_PATH, POLL_INTERVAL_SECONDS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("svitlobot")
KYIV = ZoneInfo("Europe/Kyiv")
GROUP_RE = re.compile(r"([1-6])\.([12])")
MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5,
    "червня": 6, "липня": 7, "серпня": 8, "вересня": 9,
    "жовтня": 10, "листопада": 11, "грудня": 12,
}


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, group_name TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS notification_preferences (user_id INTEGER PRIMARY KEY, live_enabled INTEGER NOT NULL DEFAULT 1, forecast_enabled INTEGER NOT NULL DEFAULT 1)")
        conn.execute("CREATE TABLE IF NOT EXISTS deliveries (user_id INTEGER NOT NULL, forecast_date TEXT NOT NULL, group_name TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (user_id, forecast_date, group_name))")
        conn.execute("CREATE TABLE IF NOT EXISTS live_reports (group_name TEXT PRIMARY KEY, status TEXT NOT NULL, reporter_ids TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS live_report_messages (group_name TEXT NOT NULL, status TEXT NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY (group_name, status, user_id))")
        conn.execute("CREATE TABLE IF NOT EXISTS bot_settings (setting TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS report_chat_candidates (chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "username" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
        if "joined_at" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN joined_at TEXT")


def saved_group(user_id: int) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT group_name FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row["group_name"] or None if row else None


def register_user(user_id: int, username: str | None) -> None:
    joined_at = datetime.now(KYIV).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            "INSERT INTO users(user_id, group_name, username, joined_at) VALUES (?, '', ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
            (user_id, username, joined_at),
        )


def set_group(user_id: int, group_name: str, username: str | None) -> None:
    joined_at = datetime.now(KYIV).isoformat(timespec="seconds")
    with db() as conn:
        conn.execute(
            "INSERT INTO users(user_id, group_name, username, joined_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET group_name=excluded.group_name, username=excluded.username",
            (user_id, group_name, username, joined_at),
        )


def notifications_enabled(user_id: int, kind: str) -> bool:
    column = "live_enabled" if kind == "live" else "forecast_enabled"
    with db() as conn:
        row = conn.execute(f"SELECT {column} AS enabled FROM notification_preferences WHERE user_id=?", (user_id,)).fetchone()
    return bool(row["enabled"]) if row else True


def set_notifications_enabled(user_id: int, kind: str, enabled: bool) -> None:
    column = "live_enabled" if kind == "live" else "forecast_enabled"
    with db() as conn:
        conn.execute(
            f"INSERT INTO notification_preferences(user_id, {column}) VALUES (?, ?) "
            f"ON CONFLICT(user_id) DO UPDATE SET {column}=excluded.{column}",
            (user_id, int(enabled)),
        )


def user_list_page(page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    page_size = 20
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        users = conn.execute(
            "SELECT user_id, username, joined_at FROM users "
            "ORDER BY CASE WHEN joined_at IS NULL THEN 0 ELSE 1 END, joined_at, user_id "
            "LIMIT ? OFFSET ?",
            (page_size, page * page_size),
        ).fetchall()
    page_count = max(1, (total + page_size - 1) // page_size)
    page = min(max(0, page), page_count - 1)
    if not users and page:
        return user_list_page(page)

    first = page * page_size + 1 if total else 0
    last = min((page + 1) * page_size, total)
    lines = [f"👥 Користувачі {first}–{last} із {total} (сторінка {page + 1}/{page_count}):"]
    for index, user in enumerate(users, start=first):
        nick = f"@{user['username']} — ID: <code>{user['user_id']}</code>" if user["username"] else f"ID: <code>{user['user_id']}</code>"
        joined = user["joined_at"]
        if joined:
            try:
                joined_text = datetime.fromisoformat(joined).astimezone(KYIV).strftime("%d.%m.%Y")
            except ValueError:
                joined_text = "дата невідома"
        else:
            joined_text = "дата невідома"
        lines.append(f"{index}. {nick} — {joined_text}")

    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(text="←", callback_data=f"users_page:{page - 1}"))
    if page + 1 < page_count:
        buttons.append(InlineKeyboardButton(text="→", callback_data=f"users_page:{page + 1}"))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
    return "\n".join(lines), keyboard


async def send_user_list(message: Message) -> None:
    text, keyboard = user_list_page(0)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


def split_group_blocks(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines()]
    result: dict[str, str] = {}
    current_key = None
    current_lines: list[str] = []

    def save() -> None:
        if current_key and current_lines:
            result[current_key] = "\n".join(current_lines).strip()

    for line in lines:
        if not line:
            continue
        match = re.search(r"Групи\s+([1-6])\.1\s+і\s+\1\.2", line, re.IGNORECASE)
        if match:
            save()
            current_key = match.group(1)
            current_lines = [line]
        elif current_key:
            current_lines.append(line)
    save()
    return result


def message_text(node: Tag) -> str:
    """Keep Telegram's explicit line breaks without splitting inline markup."""
    pieces: list[str] = []

    def visit(item) -> None:
        if isinstance(item, NavigableString):
            pieces.append(str(item))
        elif isinstance(item, Tag):
            if item.name == "br":
                pieces.append("\n")
            else:
                for child in item.children:
                    visit(child)

    visit(node)
    return re.sub(r"[ \t\xa0]+", " ", "".join(pieces)).strip()


def parse_forecast_posts(html: str) -> dict[date, dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    forecasts: dict[date, dict[str, str]] = {}
    for wrap in soup.select(".tgme_widget_message_wrap"):
        text_node = wrap.select_one(".tgme_widget_message_text")
        if not text_node:
            continue
        text = message_text(text_node)
        heading = re.search(r"Прогноз\s+на\s+(\d{1,2})\s+([а-яіїєґ]+)", text, re.IGNORECASE)
        if not heading:
            continue
        month = MONTHS.get(heading.group(2).lower())
        if not month:
            continue
        today = datetime.now(KYIV).date()
        year = today.year
        if month == 12 and today.month == 1:
            year -= 1
        elif month == 1 and today.month == 12:
            year += 1
        try:
            forecast_date = date(year, month, int(heading.group(1)))
        except ValueError:
            continue
        groups = split_group_blocks(text)
        if groups:
            forecasts[forecast_date] = groups
    return forecasts


async def fetch_forecasts(session: aiohttp.ClientSession) -> dict[date, dict[str, str]]:
    async with session.get(CHANNEL_PREVIEW_URL) as response:
        response.raise_for_status()
        return parse_forecast_posts(await response.text())


def delivery_change(user_id: int, forecast_date: date, group_name: str, content: str) -> str | None:
    with db() as conn:
        old = conn.execute("SELECT content FROM deliveries WHERE user_id=? AND forecast_date=? AND group_name=?", (user_id, forecast_date.isoformat(), group_name)).fetchone()
        if old and old["content"] == content:
            return None
        return "edited" if old else "new"


def save_delivery(user_id: int, forecast_date: date, group_name: str, content: str) -> None:
    with db() as conn:
        conn.execute("INSERT INTO deliveries(user_id, forecast_date, group_name, content) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, forecast_date, group_name) DO UPDATE SET content=excluded.content", (user_id, forecast_date.isoformat(), group_name, content))


def for_subgroup(block: str, subgroup: str) -> str:
    lines = []
    for line in block.splitlines():
        annotations = re.findall(r"\(([1-6]\.[12])\)", line)
        if annotations and subgroup not in annotations:
            continue
        lines.append(re.sub(r"\s*\([1-6]\.[12]\)", "", line))
    return "\n".join(lines)


_broadcast_lock = asyncio.Lock()
_live_report_lock = asyncio.Lock()
REPORT_CHAT_URL = "https://t.me/+xIlUFmayJIM1MDNi"


def parse_live_reports(text: str) -> list[tuple[str, str]]:
    """Extract subgroup/state reports such as '5.2 +' and '2.2 - Рогозів'."""
    found: dict[str, str] = {}
    patterns = (
        (re.compile(r"(?<!\d)([1-6]\.[12])\s*([+-])"), False),
        (re.compile(r"([+-])\s*([1-6]\.[12])(?!\d)"), True),
    )
    for pattern, reversed_groups in patterns:
        for match in pattern.finditer(text):
            group_name, sign = (match.group(2), match.group(1)) if reversed_groups else match.groups()
            found[group_name] = "on" if sign == "+" else "off"
    return list(found.items())


def record_live_report(group_name: str, status: str, reporter_id: int) -> tuple[int, bool, list[sqlite3.Row]]:
    with db() as conn:
        current = conn.execute("SELECT status, reporter_ids FROM live_reports WHERE group_name=?", (group_name,)).fetchone()
        if current and current["status"] == status:
            reporters = set(json.loads(current["reporter_ids"]))
            if reporter_id in reporters:
                rows = conn.execute("SELECT user_id, message_id FROM live_report_messages WHERE group_name=? AND status=?", (group_name, status)).fetchall()
                return len(reporters), False, rows
            reporters.add(reporter_id)
            conn.execute("UPDATE live_reports SET reporter_ids=? WHERE group_name=?", (json.dumps(sorted(reporters)), group_name))
            rows = conn.execute("SELECT user_id, message_id FROM live_report_messages WHERE group_name=? AND status=?", (group_name, status)).fetchall()
            return len(reporters), True, rows

        conn.execute("DELETE FROM live_report_messages WHERE group_name=?", (group_name,))
        conn.execute(
            "INSERT INTO live_reports(group_name, status, reporter_ids) VALUES (?, ?, ?) "
            "ON CONFLICT(group_name) DO UPDATE SET status=excluded.status, reporter_ids=excluded.reporter_ids",
            (group_name, status, json.dumps([reporter_id])),
        )
        return 1, True, []


async def publish_live_report(bot: Bot, group_name: str, status: str, count: int, previous: list[sqlite3.Row]) -> None:
    with db() as conn:
        users = conn.execute(
            "SELECT u.user_id FROM users u LEFT JOIN notification_preferences p ON p.user_id=u.user_id "
            "WHERE u.group_name=? AND COALESCE(p.live_enabled, 1)=1",
            (group_name,),
        ).fetchall()
    text = format_live_report(group_name, status, count)
    existing = {row["user_id"]: row["message_id"] for row in previous}
    for user in users:
        user_id = user["user_id"]
        try:
            if user_id in existing:
                await bot.edit_message_text(text, chat_id=user_id, message_id=existing[user_id])
            else:
                sent = await bot.send_message(user_id, text)
                with db() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO live_report_messages(group_name, status, user_id, message_id) VALUES (?, ?, ?, ?)",
                        (group_name, status, user_id, sent.message_id),
                    )
        except Exception:
            log.exception("Не вдалося оновити повідомлення про стан групи %s для %s", group_name, user_id)


def format_live_report(group_name: str, status: str, count: int, *, latest: bool = False) -> str:
    verb = "ввімкнули" if status == "on" else "вимкнули"
    noun = "людина" if count == 1 else "людини" if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14 else "людей"
    reporting_verb = "повідомила" if count == 1 else "повідомили"
    heading = "💡 Останній відомий стан" if latest else "💡 Повідомлення про стан світла"
    return (
        f"{heading}\n\n{count} {noun} з чату {REPORT_CHAT_URL} {reporting_verb}, "
        f"що світло у групі {group_name} {verb}."
    )


async def send_latest_live_report(bot: Bot, user_id: int, group_name: str | None) -> bool:
    if not group_name:
        return False
    with db() as conn:
        row = conn.execute(
            "SELECT status, reporter_ids FROM live_reports WHERE group_name=?",
            (group_name,),
        ).fetchone()
    if not row:
        return False
    count = len(json.loads(row["reporter_ids"]))
    sent = await bot.send_message(user_id, format_live_report(group_name, row["status"], count, latest=True))
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO live_report_messages(group_name, status, user_id, message_id) VALUES (?, ?, ?, ?)",
            (group_name, row["status"], user_id, sent.message_id),
        )
    return True


async def notify_bot_lifecycle(bot: Bot, online: bool) -> None:
    """Notify registered users when the bot starts or shuts down cleanly."""
    text = (
        "🟩 СвітлоБот увімкненний"
        if online
        else "🌙 SvitloBot завершує роботу.\n\n"
        "Сповіщення тимчасово призупиняться. Ми повідомимо, щойно бот знову буде на зв’язку."
    )
    try:
        with db() as conn:
            users = conn.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
    except Exception:
        log.exception("Не вдалося отримати список користувачів для повідомлення про стан бота")
        return

    sent_or_failed = 0
    for user in users:
        try:
            await bot.send_message(user["user_id"], text)
        except Exception:
            # Users may have blocked the bot; one failure must not stop the notice
            # from reaching the rest of the list.
            log.info("Не вдалося надіслати повідомлення про стан бота користувачу %s", user["user_id"])
        sent_or_failed += 1
        if sent_or_failed % 20 == 0:
            await asyncio.sleep(1)


async def send_forecasts_for_user(
    bot: Bot,
    user_id: int,
    subgroup: str,
    forecasts: dict[date, dict[str, str]],
    *,
    force: bool = False,
) -> bool:
    if not notifications_enabled(user_id, "forecast"):
        return False
    today = datetime.now(KYIV).date()
    eligible = {day: groups for day, groups in forecasts.items() if day in (today, today + timedelta(days=1))}
    if not subgroup:
        return False
    key = subgroup.split(".")[0]
    sent_any = False
    for day in (today, today + timedelta(days=1)):
        block = eligible.get(day, {}).get(key)
        if not block:
            continue
        personalized = for_subgroup(block, subgroup)
        change = delivery_change(user_id, day, subgroup, personalized)
        if not change and not force:
            continue
        title = "🔄 Актуальний прогноз" if force else "📝 Прогноз відредаговано" if change == "edited" else "⚡ Прогноз відключень"
        try:
            await bot.send_message(user_id, f"{title} для групи {subgroup} на {day.strftime('%d.%m.%Y')}\n\n{personalized}")
            save_delivery(user_id, day, subgroup, personalized)
            sent_any = True
        except Exception:
            log.exception("Не вдалося надіслати прогноз користувачу %s", user_id)
    return sent_any


async def broadcast(bot: Bot, forecasts: dict[date, dict[str, str]]) -> None:
    # A poll and a /start group-selection handler can discover the same forecast
    # at once. Keep the check/send/save sequence serialized to avoid duplicates.
    async with _broadcast_lock:
        with db() as conn:
            users = conn.execute("SELECT user_id, group_name FROM users WHERE group_name != ''").fetchall()
        for user in users:
            await send_forecasts_for_user(bot, user["user_id"], user["group_name"], forecasts)


async def forecast_worker(bot: Bot) -> None:
    timeout = aiohttp.ClientTimeout(total=25)
    headers = {"User-Agent": "Mozilla/5.0 SvitloBot/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        while True:
            try:
                await broadcast(bot, await fetch_forecasts(session))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Не вдалося отримати прогнози з каналу")
            await asyncio.sleep(max(30, POLL_INTERVAL_SECONDS))


dp = Dispatcher()
announcement_waiting: set[int] = set()
announcement_drafts: dict[int, str] = {}


def is_admin_user(user) -> bool:
    return bool(user and (user.username or "").casefold() == "izmazuka")


@dp.callback_query(F.data.startswith("users_page:"))
async def user_list_navigation(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private" or not is_admin_user(callback.from_user):
        await callback.answer("Ця дія недоступна.", show_alert=True)
        return
    try:
        page = int((callback.data or "").split(":", 1)[1])
    except ValueError:
        await callback.answer()
        return
    text, keyboard = user_list_page(page)
    await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    await callback.answer()


@dp.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(
        "Команди бота:\n"
        "/start — почати роботу або переглянути збережену групу.\n"
        "/change_group — змінити свою групу відключень.\n"
        "/live_on — увімкнути повідомлення про фактичні включення та відключення.\n"
        "/live_off — вимкнути повідомлення про фактичні включення та відключення.\n"
        "/forecast_on — увімкнути повідомлення з прогнозами.\n"
        "/forecast_off — вимкнути повідомлення з прогнозами.\n"
        "/help — показати цю довідку."
    )


@dp.message(Command("announce"))
async def announce_command(message: Message) -> None:
    if message.chat.type != "private" or not is_admin_user(message.from_user):
        await message.answer("Ця команда недоступна.")
        return
    announcement_waiting.add(message.from_user.id)
    announcement_drafts.pop(message.from_user.id, None)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Скасувати", callback_data="announce_cancel")]
    ])
    await message.answer("Напишіть текст оголошення одним повідомленням. Надсилання можна буде підтвердити або скасувати.", reply_markup=keyboard)


@dp.callback_query(F.data.in_({"announce_send", "announce_cancel"}))
async def announcement_action(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private" or not is_admin_user(callback.from_user):
        await callback.answer("Ця дія недоступна.", show_alert=True)
        return
    admin_id = callback.from_user.id
    if callback.data == "announce_cancel":
        announcement_waiting.discard(admin_id)
        announcement_drafts.pop(admin_id, None)
        await callback.message.edit_text("Оголошення скасовано.")
        await callback.answer()
        return

    draft = announcement_drafts.pop(admin_id, None)
    if not draft:
        await callback.answer("Чернетку не знайдено. Почніть командою /announce.", show_alert=True)
        return
    await callback.answer("Розпочинаю розсилку…")
    await callback.message.edit_text("Розсилку оголошення розпочато.")
    with db() as conn:
        users = conn.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
    delivered = 0
    failed = 0
    for user in users:
        try:
            await callback.bot.send_message(user["user_id"], draft)
            delivered += 1
        except Exception:
            failed += 1
            log.info("Не вдалося надіслати оголошення користувачу %s", user["user_id"])
        if (delivered + failed) % 20 == 0:
            await asyncio.sleep(1)
    await callback.message.answer(f"Розсилку завершено. Надіслано: {delivered}; не доставлено: {failed}.")


@dp.message(Command("live_off", "live_on", "forecast_off", "forecast_on"))
async def notification_commands(message: Message) -> None:
    if message.chat.type != "private":
        await message.answer("Налаштуйте сповіщення у приватному чаті з ботом.")
        return
    register_user(message.from_user.id, message.from_user.username)
    command = (message.text or "").split(maxsplit=1)[0].split("@", 1)[0].lstrip("/").casefold()
    if command.startswith("live_"):
        enabled = command == "live_on"
        set_notifications_enabled(message.from_user.id, "live", enabled)
        if not enabled:
            await message.answer("🔕 Сповіщення про фактичні включення та відключення вимкнено.")
            return
        try:
            latest_sent = await send_latest_live_report(
                message.bot,
                message.from_user.id,
                saved_group(message.from_user.id),
            )
        except Exception:
            log.exception("Не вдалося надіслати останній звіт про стан світла користувачу %s", message.from_user.id)
            latest_sent = False
        if latest_sent:
            await message.answer("🔔 Сповіщення про фактичний стан увімкнено. Надіслав останній відомий звіт для вашої групи.")
        else:
            await message.answer("🔔 Сповіщення про фактичний стан увімкнено. Нові повідомлення надходитимуть одразу після появи; останнього звіту для вашої групи поки немає.")
    else:
        enabled = command == "forecast_on"
        set_notifications_enabled(message.from_user.id, "forecast", enabled)
        if not enabled:
            await message.answer("🔕 Сповіщення з прогнозами вимкнено.")
            return
        await message.answer("🔔 Сповіщення з прогнозами увімкнено. Перевіряю найсвіжіший прогноз…")
        try:
            timeout = aiohttp.ClientTimeout(total=25)
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0 SvitloBot/1.0"}) as session:
                forecasts = await fetch_forecasts(session)
            async with _broadcast_lock:
                sent = await send_forecasts_for_user(
                    message.bot,
                    message.from_user.id,
                    saved_group(message.from_user.id) or "",
                    forecasts,
                    force=True,
                )
            if not sent:
                await message.answer("Актуального прогнозу для вашої групи зараз не знайшов. Перевірю знову автоматично.")
        except Exception:
            log.exception("Не вдалося одразу отримати актуальний прогноз для користувача %s", message.from_user.id)
            await message.answer("Не вдалося зараз завантажити прогноз. Перевірю знову автоматично.")


@dp.message(Command("bind_reports"))
async def bind_reports_chat(message: Message) -> None:
    if message.chat.type != "private":
        await message.answer("Відкрийте приватний чат із ботом і надішліть /bind_reports там.")
        return
    with db() as conn:
        candidates = conn.execute("SELECT chat_id, title FROM report_chat_candidates ORDER BY title").fetchall()
    if not candidates:
        await message.answer(
            "Поки не бачу жодної групи. Додайте бота до потрібної групи як адміністратора "
            "і дочекайтеся або надішліть там нове повідомлення, потім повторіть /bind_reports тут."
        )
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=row["title"][:60], callback_data=f"bind_report:{row['chat_id']}")]
        for row in candidates
    ])
    await message.answer("Оберіть групу, з якої надсилати повідомлення про світло:", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("bind_report:"))
async def select_reports_chat(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer("Відкрийте приватний чат із ботом.", show_alert=True)
        return
    try:
        chat_id = int((callback.data or "").split(":", 1)[1])
        with db() as conn:
            candidate = conn.execute("SELECT title FROM report_chat_candidates WHERE chat_id=?", (chat_id,)).fetchone()
        if not candidate:
            await callback.answer("Групу більше не знайдено. Надішліть /bind_reports ще раз.", show_alert=True)
            return
        member = await callback.bot.get_chat_member(chat_id, callback.from_user.id)
        if member.status not in {"administrator", "creator"}:
            await callback.answer("Прив'язати групу може лише її адміністратор.", show_alert=True)
            return
        bot_member = await callback.bot.get_chat_member(chat_id, (await callback.bot.me()).id)
        if bot_member.status not in {"administrator", "creator"}:
            await callback.answer("Спочатку зробіть бота адміністратором цієї групи.", show_alert=True)
            return
        with db() as conn:
            conn.execute(
                "INSERT INTO bot_settings(setting, value) VALUES ('report_chat_id', ?) "
                "ON CONFLICT(setting) DO UPDATE SET value=excluded.value",
                (str(chat_id),),
            )
        await callback.message.edit_text(f"✅ Групу «{candidate['title']}» прив'язано. Нові повідомлення про світло оброблятимуться.")
        await callback.answer("Групу прив'язано.")
    except Exception:
        log.exception("Не вдалося прив'язати групу зі списку")
        await callback.answer("Не вдалося прив'язати групу. Перевірте, що бот у ній адміністратор.", show_alert=True)


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def receive_live_report(message: Message) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO report_chat_candidates(chat_id, title) VALUES (?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
            (message.chat.id, message.chat.title or f"Група {message.chat.id}"),
        )
        row = conn.execute("SELECT value FROM bot_settings WHERE setting='report_chat_id'").fetchone()
    if not message.text:
        return
    if not row or int(row["value"]) != message.chat.id or not message.from_user:
        return
    reports = parse_live_reports(message.text or "")
    if not reports:
        return
    async with _live_report_lock:
        for group_name, status in reports:
            count, changed, previous = record_live_report(group_name, status, message.from_user.id)
            if changed:
                await publish_live_report(message.bot, group_name, status, count, previous)


@dp.message(CommandStart())
async def start(message: Message) -> None:
    register_user(message.from_user.id, message.from_user.username)
    if message.chat.type == "private" and is_admin_user(message.from_user):
        await send_user_list(message)
        return
    group = saved_group(message.from_user.id)
    with db() as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if group:
        await message.answer(
            f"Ваша група: {group}. Надсилатиму прогнози на сьогодні та завтра.\n"
            f"Користувачів: {user_count}"
        )
    else:
        await message.answer("Вкажіть вашу групу: надішліть номер від 1.1 до 6.2 (наприклад, 2.1).")


@dp.message(Command("change_group"))
async def change_group(message: Message) -> None:
    register_user(message.from_user.id, message.from_user.username)
    current = saved_group(message.from_user.id)
    if current:
        await message.answer(
            f"Ваша поточна група — {current}. Надішліть нову групу у форматі від 1.1 до 6.2, наприклад 4.2."
        )
    else:
        await message.answer("Надішліть вашу групу у форматі від 1.1 до 6.2, наприклад 4.2.")


@dp.message(F.text)
async def receive_group(message: Message) -> None:
    value = message.text.strip()
    if (
        message.chat.type == "private"
        and is_admin_user(message.from_user)
        and message.from_user.id in announcement_waiting
    ):
        admin_id = message.from_user.id
        announcement_waiting.discard(admin_id)
        announcement_drafts[admin_id] = value
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Надіслати всім", callback_data="announce_send"),
            InlineKeyboardButton(text="❌ Скасувати", callback_data="announce_cancel"),
        ]])
        preview = value if len(value) <= 3500 else value[:3500] + "\n…"
        await message.answer(
            f"Перевірте оголошення перед розсилкою:\n\n{preview}",
            reply_markup=keyboard,
        )
        return
    match = GROUP_RE.fullmatch(value)
    if not match:
        group = saved_group(message.from_user.id)
        if group:
            await message.answer(f"Ваша збережена група — {group}. Щоб змінити її, надішліть номер від 1.1 до 6.2.")
        else:
            await message.answer("Не вдалося розпізнати групу. Надішліть її у форматі 1.1–6.2, наприклад 2.1.")
        return
    set_group(message.from_user.id, value, message.from_user.username)
    await message.answer(f"✅ Групу {value} збережено. Надсилатиму прогнози на сьогодні та завтра.")
    # Do not make a newly registered user wait for the next polling interval.
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0 SvitloBot/1.0"}) as session:
            forecasts = await fetch_forecasts(session)
            async with _broadcast_lock:
                await send_forecasts_for_user(message.bot, message.from_user.id, value, forecasts)
    except Exception:
        log.exception("Не вдалося одразу надіслати прогноз новому користувачу")
        await message.answer("Поки не вдалося завантажити прогноз із каналу. Перевірю знову автоматично протягом кількох хвилин.")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Задайте TELEGRAM_BOT_TOKEN у змінній середовища або секретах хостингу.")
    init_db()
    bot = Bot(BOT_TOKEN)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Почати роботу з ботом"),
                BotCommand(command="help", description="Показати доступні команди"),
                BotCommand(command="change_group", description="Змінити свою групу"),
            BotCommand(command="live_off", description="Вимкнути сповіщення про фактичний стан"),
            BotCommand(command="live_on", description="Увімкнути сповіщення про фактичний стан"),
            BotCommand(command="forecast_off", description="Вимкнути сповіщення прогнозів"),
            BotCommand(command="forecast_on", description="Увімкнути сповіщення прогнозів"),
            ]
        )
    except Exception:
        log.exception("Не вдалося оновити меню команд бота")
    startup_notice: asyncio.Task | None = None

    async def announce_startup(*_args, **_kwargs) -> None:
        nonlocal startup_notice
        startup_notice = asyncio.create_task(notify_bot_lifecycle(bot, online=True))

    async def announce_shutdown(*_args, **_kwargs) -> None:
        if startup_notice and not startup_notice.done():
            startup_notice.cancel()
            await asyncio.gather(startup_notice, return_exceptions=True)
        await notify_bot_lifecycle(bot, online=False)

    dp.startup.register(announce_startup)
    dp.shutdown.register(announce_shutdown)
    worker = asyncio.create_task(forecast_worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
