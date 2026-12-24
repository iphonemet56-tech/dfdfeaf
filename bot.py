import asyncio
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Iterator
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message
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
        conn.execute("CREATE TABLE IF NOT EXISTS deliveries (user_id INTEGER NOT NULL, forecast_date TEXT NOT NULL, group_name TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (user_id, forecast_date, group_name))")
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


def user_list_lines() -> list[str]:
    with db() as conn:
        users = conn.execute(
            "SELECT user_id, username, joined_at FROM users "
            "ORDER BY CASE WHEN joined_at IS NULL THEN 0 ELSE 1 END, joined_at, user_id"
        ).fetchall()
    lines = [f"КОРИСТУВАЧІ ({len(users)}):"]
    for user in users:
        nick = f"@{user['username']}" if user["username"] else f"ID: {user['user_id']}"
        joined = user["joined_at"]
        if joined:
            try:
                joined_text = datetime.fromisoformat(joined).astimezone(KYIV).strftime("%d.%m.%Y")
            except ValueError:
                joined_text = "дата невідома"
        else:
            joined_text = "дата невідома"
        lines.append(f"{nick} — {joined_text}")
    return lines


async def send_user_list(message: Message) -> None:
    lines = user_list_lines()
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3500:
            await message.answer(chunk.rstrip())
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk.rstrip())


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


async def broadcast(bot: Bot, forecasts: dict[date, dict[str, str]]) -> None:
    today = datetime.now(KYIV).date()
    eligible = {day: groups for day, groups in forecasts.items() if day in (today, today + timedelta(days=1))}
    with db() as conn:
        users = conn.execute("SELECT user_id, group_name FROM users").fetchall()
    for user in users:
        subgroup = user["group_name"]
        key = subgroup.split(".")[0]
        for day in (today, today + timedelta(days=1)):
            block = eligible.get(day, {}).get(key)
            if not block:
                continue
            personalized = for_subgroup(block, subgroup)
            change = delivery_change(user["user_id"], day, subgroup, personalized)
            if not change:
                continue
            title = "📝 Прогноз відредаговано" if change == "edited" else "⚡ Прогноз відключень"
            try:
                await bot.send_message(user["user_id"], f"{title} для групи {subgroup} на {day.strftime('%d.%m.%Y')}\n\n{personalized}")
                save_delivery(user["user_id"], day, subgroup, personalized)
            except Exception:
                log.exception("Не вдалося надіслати прогноз користувачу %s", user["user_id"])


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


@dp.message(CommandStart())
async def start(message: Message) -> None:
    register_user(message.from_user.id, message.from_user.username)
    if (
        message.chat.type == "private"
        and (message.from_user.username or "").casefold() == "izmazuka"
    ):
        await send_user_list(message)
        return
    group = saved_group(message.from_user.id)
    if group:
        await message.answer(f"Ваша група: {group}. Надсилатиму прогнози на сьогодні та завтра.")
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
            await broadcast(message.bot, await fetch_forecasts(session))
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
                BotCommand(command="change_group", description="Змінити свою групу"),
            ]
        )
    except Exception:
        log.exception("Не вдалося оновити меню команд бота")
    worker = asyncio.create_task(forecast_worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
