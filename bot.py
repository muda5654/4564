import asyncio
import hashlib
import html
import io
import logging
import os
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiohttp import web

import db
from schedule import (class_hash, format_all, format_text, grade_of,
                      load_file_schedule, norm_class, parse_date, parse_site, render_image, visible)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
URL = os.getenv("SCHEDULE_URL",
                "https://school34-ku.ru/raspisanie-urokov-grafik-konsultatsij/godovoj-kalendarnyj-uchebnyj-grafik-2")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "300"))  # секунды (5 минут)
# Куда слать и где закреплять копию БД. Лучше отдельная приватная группа/канал, где бот — админ.
# Если не задано — копии идут админу в личку.
BACKUP_CHAT = int(os.getenv("BACKUP_CHAT_ID") or ADMIN_ID)
# Как часто слать копию (0 — выключить). В отдельный чат — каждый час, в личку админу — раз в сутки.
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "1" if os.getenv("BACKUP_CHAT_ID") else "24"))
IDEAS_CHAT_ENV = os.getenv("IDEAS_CHAT_ID")                # (необязательно) id группы для идей; обычно задаётся командой /ideas_here
IDEA_WAIT_SEC = 600                                       # сколько ждём текст идеи после нажатия кнопки
IDEA_MAX_LEN = 2000
MAX_DB_SIZE = 20 * 1024 * 1024                            # лимит Telegram на скачивание файла ботом
TEST_FILE = Path(__file__).with_name("test_schedule.json")

BTN_SCHEDULE, BTN_IMAGE, BTN_ADMIN = "📝 Расписание", "🖼 Картинкой", "🛠 Админ-панель"
BTN_SETTINGS = "⚙️ Настройки"
BTN_CHANGE = "🔄 Сменить класс"  # старая кнопка (у кого клавиатура ещё не обновилась)
BTN_BELLS = "🔔 Расписание звонков"
BTN_LEFT = "⏰ До звонка"

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.getenv("SCHOOL_TZ", "Asia/Yekaterinburg"))  # часовой пояс школы
except Exception:
    TZ = timezone(timedelta(hours=5))


def now_local():
    return datetime.now(TZ)


# Время уроков (для кнопки «До звонка»)
BELLS_WEEKDAY = [("8.30", "9.15"), ("9.25", "10.10"), ("10.25", "11.10"), ("11.25", "12.10"), ("12.25", "13.10"),
                 ("13.25", "14.10"), ("14.20", "15.05"), ("15.15", "16.00"), ("16.10", "16.55")]
BELLS_SAT = [("8.30", "9.15"), ("9.20", "10.05"), ("10.10", "10.55"), ("11.10", "11.55"), ("12.00", "12.45"),
             ("12.50", "13.35")]

# Расписание звонков (кнопка «Расписание звонков» у пользователей)
BELLS_TEXT = """🔔 Расписание звонков (пн–пт)
1. 8.30 – 9.15 (перемена 10 мин)
2. 9.25 – 10.10 (перемена 15 мин)
3. 10.25 – 11.10 (перемена 15 мин)
4. 11.25 – 12.10 (перемена 15 мин)
5. 12.25 – 13.10 (перемена 15 мин)
6. 13.25 – 14.10 (перемена 10 мин)
7. 14.20 – 15.05 (перемена 10 мин)
8. 15.15 – 16.00 (перемена 10 мин)
9. 16.10 – 16.55

🍽 Питание (по строкам таблицы):
3 урок: 5абвгдек 6авл
4 урок: 7абвгд 8абв
5 урок: 8е 6абвгд 10а 11аб
6 урок: 5к 6бгдекл 8гд

🔔 Суббота
1. 8.30 – 9.15 (перемена 5 мин)
2. 9.20 – 10.05 (перемена 5 мин)
3. 10.10 – 10.55 (перемена 15 мин)
4. 11.10 – 11.55 (перемена 5 мин)
5. 12.00 – 12.45 (перемена 5 мин)
6. 12.50 – 13.35

🍽 Питание (суббота):
3 урок: 9абвгд 10а 11аб"""

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("school_bot")
router = Router()


class S:  # рабочая копия в памяти; всё важное дублируется в SQLite (db.py) и грузится при старте
    site = {"date": "", "classes": {}}
    file = None            # расписание из файла админа
    mode = "site"          # "site" | "file"
    maintenance = False    # тех. работы
    users = {}             # user_id -> класс
    prefs = {}             # user_id -> {"notify": 0/1, "notify_img": 0/1}
    seen = {}              # user_id -> хэш расписания, которое он уже получил
    known = {}             # user_id -> {"first": ts, "last": ts} (без админа)
    archive = {}           # 'YYYY-MM-DD' -> расписание на этот день (хранится 2 недели)
    stats = Counter()      # text, image, notified, blocked, ...
    started = time.time()
    last_check = None
    last_error = None
    ui_messages = {}          # user_id -> set(message_id)
    menu_msg = {}             # user_id -> id сообщения, на котором висит меню-клавиатура
    backup_pin = None         # id закреплённого сообщения с последней копией БД
    backup_mark = None        # db.changes() на момент последней копии
    idea_wait = {}            # user_id -> время, когда нажал «Подать идею» (ждём от него текст)


def load_state():
    """Поднимает всё сохранённое после перезапуска."""
    db.init()
    reload_state()
    if not db.kv_get("ui_kb_fix_v1"):  # старые записи могли включать сообщения с меню — не удаляем их
        for uid in list(S.ui_messages):
            db.kv_set(f"ui:{uid}", None)
        S.ui_messages.clear()
        db.kv_set("ui_kb_fix_v1", True)


def reload_state():
    """Перечитывает рабочую копию в памяти из БД (при старте и после загрузки БД админом)."""
    S.users, S.seen, S.known, S.prefs = db.load_users()
    S.stats = Counter(db.load_stats())
    S.mode = db.kv_get("mode", "site")
    S.maintenance = db.kv_get("maintenance", False)
    S.file = db.kv_get("file")
    S.site = db.kv_get("site", S.site)
    S.archive = db.kv_get("archive", {})
    S.ui_messages = {int(k[3:]): set(v) for k, v in db.kv_items("ui:")}
    old_ui = db.kv_get("ui_messages")  # миграция со старого формата (один большой JSON)
    if old_ui:
        for k, v in old_ui.items():
            S.ui_messages.setdefault(int(k), set()).update(v)
            db.kv_set(f"ui:{k}", sorted(S.ui_messages[int(k)]))
        db.kv_set("ui_messages", None)
    if S.mode == "file" and not S.file:
        S.mode = "site"
    archive_current()
    log.info("Загружено из БД: пользователей %d, с классом %d, режим %s, тех.работы %s",
             len(S.known), len(S.users), S.mode, S.maintenance)


PREF_DEFAULTS = {"notify": 1, "notify_img": 0}


def pref(uid, key) -> int:
    return S.prefs.get(uid, {}).get(key, PREF_DEFAULTS[key])


def set_pref(uid, key, value):
    S.prefs.setdefault(uid, {})[key] = int(value)
    db.save_pref(uid, key, value)


def inc(name):
    S.stats[name] += 1
    db.inc_stat(name)


def archive_current():
    """Запоминает действующее расписание под его датой, чтобы «До звонка» знал уроки на каждый день."""
    sch = current()
    d = parse_date(sch.get("date", ""), now_local().date())
    if not d or not sch.get("classes"):
        return
    key = d.isoformat()
    changed = S.archive.get(key) != sch
    if changed:
        S.archive[key] = sch
    old = (now_local().date() - timedelta(days=14)).isoformat()
    for k in [k for k in S.archive if k < old]:
        del S.archive[k]
        changed = True
    if changed:
        db.kv_set("archive", S.archive)


def schedule_for(d):
    """Расписание на дату d (date) или None."""
    sch = S.archive.get(d.isoformat())
    if sch:
        return sch
    cur = current()
    # дату в заголовке не распознали (например, тестовый файл) — считаем, что это расписание на сегодня
    if d == now_local().date() and parse_date(cur.get("date", ""), d) is None and cur.get("classes"):
        return cur
    return None


def set_mode(mode):
    S.mode = mode
    db.kv_set("mode", mode)
    archive_current()


def set_file(sch):
    S.file = sch
    db.kv_set("file", sch)
    archive_current()


def set_maintenance(v: bool):
    S.maintenance = v
    db.kv_set("maintenance", v)


def current():
    return S.file if (S.mode == "file" and S.file) else S.site


def is_admin(user) -> bool:
    return bool(user) and user.id == ADMIN_ID


# ---------- тех. работы ----------
class Stats(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        chat = data.get("event_chat")
        if u and not is_admin(u) and (chat is None or chat.type == "private"):
            now = time.time()
            uname, name = u.username or "", u.full_name or ""
            rec = S.known.get(u.id)
            if rec is None:
                S.known[u.id] = {"first": now, "last": now, "username": uname, "name": name, "saved": now}
                db.save_known(u.id, now, now, uname, name)
            elif (rec.get("username") != uname or rec.get("name") != name
                  or now - rec["last"] > 60 or rec.get("saved") is None):
                rec.update(last=now, saved=now, username=uname, name=name)
                db.save_known(u.id, rec["first"], now, uname, name)
            else:
                rec["last"] = now
        return await handler(event, data)


class Maintenance(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if S.maintenance and not is_admin(user):
            inc("blocked")
            if isinstance(event, CallbackQuery):
                await event.answer("🛠 Идут технические работы", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🛠 Идут технические работы. Попробуйте позже.")
            return
        return await handler(event, data)


router.message.outer_middleware(Stats())
router.callback_query.outer_middleware(Stats())
router.message.outer_middleware(Maintenance())
router.callback_query.outer_middleware(Maintenance())


# ---------- сайт + уведомления ----------
async def fetch_site():
    try:
        async with aiohttp.ClientSession(
            headers={"User-Agent": "Mozilla/5.0 (compatible; SchoolScheduleBot/1.0)"},
            timeout=aiohttp.ClientTimeout(total=25),
        ) as s:
            async with s.get(URL) as r:
                r.raise_for_status()
                S.site = parse_site(await r.text())
                db.kv_set("site", S.site)
                archive_current()
        S.last_error = None
    except Exception as e:
        S.last_error = f"{type(e).__name__}: {e}"
        log.warning("Ошибка проверки сайта: %s", S.last_error)
    S.last_check = now_local().strftime("%d.%m %H:%M:%S")


def mark_seen(uid):
    sch, cls = current(), S.users.get(uid)
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is not None:
        S.seen[uid] = class_hash(sch["date"], lessons)
        db.save_seen(uid, S.seen[uid])


async def safe_call(fn, *args, **kwargs):
    """Вызов Telegram API; при флуд-лимите ждёт и повторяет один раз."""
    try:
        return await fn(*args, **kwargs)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await fn(*args, **kwargs)


async def notify_changes(bot: Bot):
    """Шлёт обновления тем, у кого расписание класса изменилось. На тех. работах молчит —
    пользователи получат всё после их отключения."""
    if S.maintenance:
        return
    sch = current()
    for uid, cls in list(S.users.items()):
        lessons = sch["classes"].get(cls)
        if lessons is None:
            continue
        h = class_hash(sch["date"], lessons)
        if uid not in S.seen:
            S.seen[uid] = h
            db.save_seen(uid, h)
            continue
        if S.seen[uid] == h:
            continue
        S.seen[uid] = h  # даже при ошибке, чтобы не слать повторно каждые 5 минут
        db.save_seen(uid, h)
        if not pref(uid, "notify"):  # пользователь выключил уведомления — просто помечаем как «получено»
            continue
        try:
            if pref(uid, "notify_img"):
                png = await asyncio.to_thread(render_image, cls, sch["date"], lessons)
                await safe_call(bot.send_photo, uid, BufferedInputFile(png, "schedule.png"),
                                caption="🔔 Расписание обновилось!")
            else:
                await safe_call(
                    bot.send_message,
                    uid, "🔔 <b>Расписание обновилось!</b>\n\n" + format_text(cls, sch["date"], lessons),
                    parse_mode="HTML")
            inc("notified")
            await asyncio.sleep(0.05)
        except Exception as e:
            log.warning("Не отправлено %s: %s", uid, e)


async def poll_loop(bot: Bot):
    while True:
        try:
            await fetch_site()
            await notify_changes(bot)
        except Exception:
            log.exception("Сбой в цикле проверки")
        await asyncio.sleep(CHECK_INTERVAL)


# ---------- управление интерфейсом ----------
async def forget_ui(uid: int, bot: Bot):
    """Удаляет старые сообщения-интерфейсы бота пользователя."""
    S.idea_wait.pop(uid, None)  # ушёл в другой раздел — больше не ждём от него идею
    ids = list(S.ui_messages.get(uid, set()))
    if not ids:
        return
    for mid in ids:
        try:
            await bot.delete_message(uid, mid)
        except TelegramBadRequest:
            pass
        except Exception as e:
            log.debug("Не удалось удалить UI-сообщение %s/%s: %s", uid, mid, e)
    S.ui_messages.pop(uid, None)
    db.kv_set(f"ui:{uid}", None)


def remember_ui(uid: int, message: Message):
    S.ui_messages.setdefault(uid, set()).add(message.message_id)
    db.kv_set(f"ui:{uid}", sorted(S.ui_messages[uid]))


async def send_ui(bot: Bot, uid: int, text: str, **kwargs):
    """Показывает новый экран и автоматически убирает предыдущий."""
    await forget_ui(uid, bot)
    msg = await bot.send_message(uid, text, **kwargs)
    # Сообщение, к которому привязано меню-клавиатура, удалять нельзя: клиент Telegram (особенно ПК)
    # убирает кнопки вместе с ним. Поэтому такие сообщения не попадают в список «старых экранов».
    if not isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup):
        remember_ui(uid, msg)
    return msg

async def send_ui_photo(bot: Bot, uid: int, photo, **kwargs):
    """Показывает новый экран-картинку вместо старого UI."""
    await forget_ui(uid, bot)
    msg = await bot.send_photo(uid, photo, **kwargs)
    remember_ui(uid, msg)
    return msg

async def send_menu(bot: Bot, user, text: str, forget: bool = False):
    """Отправляет сообщение, которое держит меню кнопок внизу. Оно не удаляется вместе с «экранами»;
    предыдущее такое сообщение убираем только ПОСЛЕ того, как появилось новое (меню не пропадает)."""
    uid = user.id
    if forget:
        await forget_ui(uid, bot)
    msg = await bot.send_message(uid, text, reply_markup=main_kb(user), parse_mode="HTML")
    old = S.menu_msg.get(uid)
    S.menu_msg[uid] = msg.message_id
    if old:
        try:
            await bot.delete_message(uid, old)
        except Exception:
            pass
    return msg


# ---------- клавиатуры ----------
def main_kb(user):
    kb = ReplyKeyboardBuilder()
    kb.button(text=BTN_SCHEDULE)
    kb.button(text=BTN_IMAGE)
    kb.button(text=BTN_BELLS)
    kb.button(text=BTN_LEFT)
    kb.button(text=BTN_SETTINGS)
    if is_admin(user):
        kb.button(text=BTN_ADMIN)
        kb.adjust(2, 2, 2)
    else:
        kb.adjust(2, 2, 1)
    return kb.as_markup(resize_keyboard=True, is_persistent=True)  # is_persistent: кнопки не сворачиваются


def cid(cls: str) -> str:
    """Короткий id класса для callback_data (лимит Telegram — 64 байта, а названия кириллицей длинные)."""
    return hashlib.md5(cls.encode()).hexdigest()[:8]


def find_class(val: str, classes):
    return next((c for c in classes if cid(c) == val or c == val), None)  # c == val — старые кнопки


def grades_kb():
    grades = sorted({grade_of(c) for c in current()["classes"]})
    kb = InlineKeyboardBuilder()
    for g in grades:
        kb.button(text=f"{g} классы", callback_data=f"g:{g}")
    kb.adjust(3)
    return kb.as_markup()


async def safe_edit(cb: CallbackQuery, text: str, kb=None):
    """Редактирует сообщение; если нельзя (например, это фото) — отправляет новое."""
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


async def ask_grade(m: Message, bot: Bot, prefix: str = ""):
    if not current()["classes"]:
        return await send_ui(bot, m.from_user.id, "Расписание ещё не загружено, попробуйте через минуту 🙏")
    await send_ui(bot, m.from_user.id, prefix + "🎓 <b>Выбери параллель:</b>",
                  reply_markup=grades_kb(), parse_mode="HTML")


# ---------- пользователь ----------
@router.message(CommandStart())
async def start(m: Message, bot: Bot):
    cls = S.users.get(m.from_user.id)
    if cls:
        await send_menu(bot, m.from_user,
                        f"👋 <b>Школьный бот №34</b>\n\n🎓 Твой класс: <b>{html.escape(cls)}</b>\n\nВыбери нужный раздел ниже 👇",
                        forget=True)
    else:
        await send_menu(bot, m.from_user, "👋 <b>Школьный бот №34</b>\n\nСначала выбери свой класс 👇", forget=True)
        await ask_grade(m, bot)


@router.callback_query(F.data.startswith("g:"))
async def pick_grade(cb: CallbackQuery, bot: Bot):
    g = int(cb.data[2:])
    classes = sorted(c for c in current()["classes"] if grade_of(c) == g)
    kb = InlineKeyboardBuilder()
    for c in classes:
        kb.button(text=c, callback_data=f"c:{cid(c)}")
    kb.button(text="⬅️ Назад", callback_data="chg")
    kb.adjust(3)
    await safe_edit(cb, f"{g} классы — выбери свой:", kb.as_markup())
    remember_ui(cb.from_user.id, cb.message)
    await cb.answer()


@router.callback_query(F.data.startswith("c:"))
async def pick_class(cb: CallbackQuery, bot: Bot):
    cls = find_class(cb.data[2:], current()["classes"])
    if cls is None:
        await cb.answer("Такого класса уже нет в расписании, выбери заново", show_alert=True)
        return await safe_edit(cb, "🎓 <b>Выбери параллель:</b>", grades_kb())
    S.users[cb.from_user.id] = cls
    db.save_class(cb.from_user.id, cls)
    mark_seen(cb.from_user.id)
    await safe_edit(cb, f"✅ Класс: <b>{html.escape(cls)}</b>")
    remember_ui(cb.from_user.id, cb.message)
    await send_menu(bot, cb.from_user, "Готово! Выбери раздел ниже 👇")
    await cb.answer()


@router.callback_query(F.data == "chg")
async def change_cb(cb: CallbackQuery, bot: Bot):
    await safe_edit(cb, "🎓 <b>Выбери параллель:</b>", grades_kb())
    remember_ui(cb.from_user.id, cb.message)
    await cb.answer()


def settings_text(uid) -> str:
    cls = S.users.get(uid)
    return ("⚙️ <b>Настройки</b>\n\n"
            f"🎓 Класс: <b>{html.escape(cls) if cls else 'не выбран'}</b>\n"
            f"🔔 Уведомления об изменении расписания: <b>{'включены' if pref(uid, 'notify') else 'выключены'}</b>\n"
            f"📨 Присылать уведомления: <b>{'картинкой' if pref(uid, 'notify_img') else 'текстом'}</b>\n\n"
            "📣 <i>Важные сообщения от администрации (рассылки) отключить нельзя.</i>")


def settings_kb(uid):
    kb = InlineKeyboardBuilder()
    kb.button(text="🎓 Сменить класс", callback_data="chg")
    kb.button(text=f"🔔 Уведомления: {'ВКЛ ✅' if pref(uid, 'notify') else 'выкл 🔕'}", callback_data="s:notify")
    kb.button(text=f"📨 Формат: {'картинка 🖼' if pref(uid, 'notify_img') else 'текст 📝'}", callback_data="s:fmt")
    kb.adjust(1)
    return kb.as_markup()


@router.message(F.text.in_({BTN_SETTINGS, BTN_CHANGE}))
async def settings_btn(m: Message, bot: Bot):
    await send_ui(bot, m.from_user.id, settings_text(m.from_user.id), reply_markup=settings_kb(m.from_user.id), parse_mode="HTML")


@router.callback_query(F.data.startswith("s:"))
async def settings_cb(cb: CallbackQuery, bot: Bot):
    uid, act = cb.from_user.id, cb.data[2:]
    if act == "notify":
        on = not pref(uid, "notify")
        set_pref(uid, "notify", on)
        if on:
            mark_seen(uid)  # не присылать то, что изменилось, пока уведомления были выключены
    elif act == "fmt":
        set_pref(uid, "notify_img", not pref(uid, "notify_img"))
    await safe_edit(cb, settings_text(uid), settings_kb(uid))
    remember_ui(uid, cb.message)
    await cb.answer("Сохранено")


async def send_schedule(m: Message, bot: Bot, as_image: bool):
    cls, sch = S.users.get(m.from_user.id), current()
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is None:
        return await ask_grade(m, bot, "Сначала выбери класс 👇\n\n")
    mark_seen(m.from_user.id)
    inc("image" if as_image else "text")
    if as_image:
        png = await asyncio.to_thread(render_image, cls, sch["date"], lessons)
        await send_ui_photo(bot, m.from_user.id, BufferedInputFile(png, "schedule.png"),
                            caption=f"🖼 <b>Расписание {html.escape(cls)}</b>", parse_mode="HTML")
    else:
        await send_ui(bot, m.from_user.id, format_text(cls, sch["date"], lessons), parse_mode="HTML")


@router.message(F.text == BTN_SCHEDULE)
async def btn_text(m: Message, bot: Bot):
    await send_schedule(m, bot, False)


@router.message(F.text == BTN_IMAGE)
async def btn_img(m: Message, bot: Bot):
    await send_schedule(m, bot, True)


def _min(t: str) -> int:
    h, m = t.split(".")
    return int(h) * 60 + int(m)


def _fmt_left(mins: int) -> str:
    h, m = divmod(mins, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин"


WEEKDAYS = ["понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье"]
WEEKDAYS_NOM = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
              "октября", "ноября", "декабря"]


def day_countdown(lessons: list, now: datetime):
    """Отсчёт внутри сегодняшнего дня -> (текст, закончено). закончено=True: уроков нет или уже кончились."""
    bells = BELLS_SAT if now.weekday() == 5 else BELLS_WEEKDAY
    t = now.hour * 60 + now.minute
    subj = {l["n"]: l["subject"] for l in visible(lessons) if 1 <= l["n"] <= len(bells)}
    if not subj:
        return None, True
    name = lambda i: html.escape(subj[i]) if subj.get(i) not in (None, "", "---") else "окно"
    first_n, last_n = min(subj), max(subj)
    head = f"🕒 Сейчас {now:%H:%M}\n"
    if t < _min(bells[first_n - 1][0]):
        return (head + f"🌅 Уроки ещё не начались. Первый урок — {first_n}-й в {bells[first_n - 1][0]}: {name(first_n)}\n"
                f"⏳ Осталось: {_fmt_left(_min(bells[first_n - 1][0]) - t)}"), False
    if t >= _min(bells[last_n - 1][1]):
        return None, True
    for i, (a, b) in enumerate(bells, 1):
        if _min(a) <= t < _min(b):
            nxt = f"\nДальше: {name(i + 1)}" if i < last_n else "\nЭто твой последний урок 🏁"
            return head + f"📚 Идёт {i}-й урок: {name(i)}\n⏳ До звонка: {_fmt_left(_min(b) - t)}{nxt}", False
        if t < _min(a):
            return head + f"☕ Перемена. До {i}-го урока ({name(i)}): {_fmt_left(_min(a) - t)}", False
    return None, True


def countdown_text(cls: str) -> str:
    """Сегодняшние уроки, пока они идут; после окончания — расписание на ближайший следующий день."""
    now = now_local()
    today = now.date()
    head = f"🕒 Сейчас {now:%H:%M}\n"
    if now.weekday() == 6:
        intro = "😴 Сегодня воскресенье — уроков нет!"
    else:
        sch = schedule_for(today)
        lessons = sch["classes"].get(cls) if sch else None
        if sch is None:
            intro = "ℹ️ Расписания на сегодня у бота нет."
        elif lessons is None:
            intro = f"ℹ️ Класса {html.escape(cls)} нет в расписании на сегодня."
        else:
            text, done = day_countdown(lessons, now)
            if not done:
                return text + f"\n\n<i>По расписанию: {html.escape(sch['date'])}</i>"
            intro = ("🎉 Твои уроки на сегодня закончились. Свобода!" if visible(lessons)
                     else "🎉 Сегодня у твоего класса нет уроков!")
    for k in range(1, 8):
        d = today + timedelta(days=k)
        nsch = schedule_for(d)
        nl = nsch["classes"].get(cls) if nsch else None
        if nl is None or not visible(nl):
            continue
        bells = BELLS_SAT if d.weekday() == 5 else BELLS_WEEKDAY
        firsts = [l["n"] for l in visible(nl) if 1 <= l["n"] <= len(bells)]
        start = f" Первый урок в {bells[min(firsts) - 1][0]}." if firsts else ""
        label = "Завтра" if k == 1 else f"В {WEEKDAYS[d.weekday()]}"
        return (f"{head}{intro}\n\n📆 {label}, {d.day} {MONTHS_GEN[d.month - 1]} ({WEEKDAYS_NOM[d.weekday()]}).{start}\n\n"
                + format_text(cls, nsch["date"], nl))
    return (f"{head}{intro}\n\nРасписание на завтра ещё не опубликовано — "
            f"как только оно появится, я пришлю уведомление 🔔")


@router.message(F.text == BTN_LEFT)
async def left_btn(m: Message, bot: Bot):
    cls = S.users.get(m.from_user.id)
    if not cls or not current()["classes"]:
        return await ask_grade(m, bot, "Сначала выбери класс 👇\n\n")
    inc("left")
    await send_ui(bot, m.from_user.id, countdown_text(cls), parse_mode="HTML")


@router.message(F.text == BTN_BELLS)
async def bells(m: Message, bot: Bot):
    inc("bells")
    await send_ui(bot, m.from_user.id, BELLS_TEXT)


# ---------- админ-панель ----------
def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🛠 Тех. работы: {'ВКЛ ✅' if S.maintenance else 'выкл'}", callback_data="a:maint")
    kb.button(text="📊 Статистика", callback_data="a:stats")
    kb.button(text="📣 Рассылка", callback_data="a:say")
    kb.button(text="💡 Подать идею", callback_data="a:idea")
    kb.button(text="📚 Вся школа текстом", callback_data="a:all")
    kb.button(text="👥 Кто в каком классе", callback_data="a:ul")
    kb.button(text="📄 Загрузить файл (.json)", callback_data="a:upload")
    kb.button(text="🧪 Тестовое расписание", callback_data="a:test")
    kb.button(text="📥 Скачать шаблон", callback_data="a:tpl")
    kb.button(text=f"🔀 Режим: {'ФАЙЛ' if S.mode == 'file' else 'САЙТ'}", callback_data="a:mode")
    kb.button(text="🔄 Проверить сайт сейчас", callback_data="a:check")
    kb.button(text="🗑 Удалить файл", callback_data="a:del")
    kb.button(text="💾 Скачать БД", callback_data="a:dbget")
    kb.button(text="📤 Загрузить БД", callback_data="a:dbput")
    kb.adjust(1, 2, 1, 1, 1, 2, 1, 1, 1, 1, 2)
    return kb.as_markup()


def stats_text():
    now = time.time()
    day = now - 86400
    total = len(S.known)
    users = [c for uid, c in S.users.items() if uid != ADMIN_ID]
    active = sum(1 for k in S.known.values() if k["last"] > day)
    new = sum(1 for k in S.known.values() if k["first"] > day)
    muted = sum(1 for uid in S.known if not pref(uid, "notify"))
    by_grade = Counter(grade_of(c) for c in users)
    grades = "\n".join(f"  {g} кл.: {n}" for g, n in sorted(by_grade.items())) or "  —"
    top = "\n".join(f"  {html.escape(c)}: {n}" for c, n in Counter(users).most_common(5)) or "  —"
    up = int(now - S.started)
    return (f"📊 <b>Статистика</b>\n"
            f"👥 Пользователей: <b>{total}</b> (выбрали класс: {len(users)})\n"
            f"🟢 Активны за 24 ч: {active}\n"
            f"🆕 Новых за 24 ч: {new}\n\n"
            f"<b>По параллелям:</b>\n{grades}\n\n"
            f"<b>Топ классов:</b>\n{top}\n\n"
            f"📝 Расписаний текстом: {S.stats['text']}\n"
            f"🖼 Картинкой: {S.stats['image']}\n"
            f"⏰ «До звонка»: {S.stats['left']}\n"
            f"🔔 Открыли звонки: {S.stats['bells']}\n"
            f"🔔 Уведомлений отправлено: {S.stats['notified']}\n"
            f"🔕 Выключили уведомления: {muted}\n"
            f"📣 Рассылок: {S.stats['broadcast']}\n"
            f"💡 Идей получено: {S.stats['ideas']}\n"
            f"🛠 Отказов на тех. работах: {S.stats['blocked']}\n"
            f"⏱ Бот работает: {up // 3600} ч {up % 3600 // 60} мин\n"
            f"<i>Всё хранится в базе данных и сохраняется после перезапуска.</i>")


@router.message(Command("say"))
async def say_cmd(m: Message, bot: Bot):
    """/say all текст | /say 5 текст | /say 5а текст — рассылка."""
    if not is_admin(m.from_user):
        return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) < 3:
        return await m.answer(SAY_HELP, parse_mode="HTML")
    target, text = parts[1].lower(), parts[2]
    if target in ("all", "все"):
        ids = list(S.known)
    else:
        classes = set(match_classes(target))
        ids = [u for u, c in S.users.items() if c in classes]
    ids = [u for u in ids if u != ADMIN_ID]
    if not ids:
        return await m.answer("Некому отправлять: такого класса/получателей нет.")
    ok = 0
    for uid in ids:
        try:
            await safe_call(bot.send_message, uid, "📣 <b>Сообщение от администрации</b>\n\n" + html.escape(text),
                            parse_mode="HTML")
            ok += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            log.warning("Рассылка: не доставлено %s: %s", uid, e)
    inc("broadcast")
    await m.answer(f"✅ Доставлено: {ok} из {len(ids)}")


SAY_HELP = ("📣 <b>Рассылка</b>\n"
            "<code>/say all Текст</code> — всем\n"
            "<code>/say 5 Текст</code> — всем пятиклассникам\n"
            "<code>/say 5а Текст</code> — одному классу")


# ---------- кто в каком классе ----------
def match_classes(target: str) -> list:
    """'5' -> все 5-е классы; '5а' -> 5а (и 5а с профилем); берутся только классы, где есть пользователи."""
    present = set(S.users.values())
    target = target.strip().lower()
    if target.isdigit():
        found = [c for c in present if grade_of(c) == int(target)]
    else:
        cls = norm_class(target)
        found = [c for c in present if cls and (c == cls or c.startswith(cls + " "))]
    return sorted(found, key=lambda c: (grade_of(c), c))


def class_uids(cls: str) -> list:
    return sorted(u for u, c in S.users.items() if c == cls and u != ADMIN_ID)


def user_line(uid: int) -> str:
    rec = S.known.get(uid, {})
    un, name = rec.get("username"), rec.get("name")
    if un:
        who = f"@{html.escape(un)}" + (f" · {html.escape(name)}" if name else "")
    else:
        who = f'<a href="tg://user?id={uid}">{html.escape(name or "без имени")}</a> · нет username'
    return f"• {who} · <code>{uid}</code>"


def users_report(classes: list, limit: int = 3800) -> list:
    lines = []
    for c in classes:
        uids = class_uids(c)
        lines.append(f"🎓 <b>{html.escape(c)}</b> — {len(uids)} чел.")
        lines += [user_line(u) for u in uids]
        lines.append("")
    chunks, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += ln + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def users_overview_kb():
    kb = InlineKeyboardBuilder()
    counts = Counter(c for u, c in S.users.items() if u != ADMIN_ID)
    for c in sorted(counts, key=lambda c: (grade_of(c), c)):
        kb.button(text=f"{c} ({counts[c]})", callback_data=f"a:uc:{cid(c)}")
    kb.adjust(3)
    return kb.as_markup()


USERS_HELP = ("👥 <b>Кто в каком классе</b>\nВыбери класс (в скобках — сколько человек).\n"
              "Или командой: <code>/users 5а</code> · <code>/users 5</code> (вся параллель)")


@router.message(Command("users"))
async def users_cmd(m: Message):
    if not is_admin(m.from_user):
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        if not any(u != ADMIN_ID for u in S.users):
            return await m.answer("Пока никто не выбрал класс.")
        return await m.answer(USERS_HELP, reply_markup=users_overview_kb(), parse_mode="HTML")
    classes = match_classes(parts[1])
    if not classes:
        return await m.answer("Такого класса нет среди выбранных пользователями.")
    for chunk in users_report(classes):
        await m.answer(chunk, parse_mode="HTML")


# ---------- выгрузка / загрузка БД ----------
async def send_db(bot: Bot, chat_id: int, caption: str):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "export.db")
        await asyncio.to_thread(db.export_to, path)
        data = Path(path).read_bytes()
    name = f"bot_{now_local():%Y-%m-%d_%H-%M}.db"
    return await safe_call(bot.send_document, chat_id, BufferedInputFile(data, name), caption=caption)


async def backup_once(bot: Bot):
    """Шлёт копию БД в BACKUP_CHAT и закрепляет её (по закрепу бот находит копию после стирания диска)."""
    msg = await send_db(bot, BACKUP_CHAT,
                        "🗓 Автоматическая копия БД. Бот сам восстановит её из закрепа, если хостинг сотрёт диск.")
    try:
        await bot.pin_chat_message(BACKUP_CHAT, msg.message_id, disable_notification=True)
        old, S.backup_pin = S.backup_pin, msg.message_id
        if old and old != msg.message_id:
            try:
                await bot.unpin_chat_message(BACKUP_CHAT, old)
                await bot.delete_message(BACKUP_CHAT, old)  # чтобы не копились старые файлы
            except Exception:
                pass
    except Exception as e:
        log.warning("Не удалось закрепить копию БД (авто-восстановление не сработает): %s", e)
    S.backup_mark = db.changes()
    db.kv_set("last_backup", time.time())


async def backup_loop(bot: Bot):
    """Периодически присылает копию БД — на случай, если хостинг сотрёт диск."""
    if BACKUP_HOURS <= 0:
        return
    interval = BACKUP_HOURS * 3600
    while True:
        wait = max(60.0, db.kv_get("last_backup", 0) + interval - time.time())
        await asyncio.sleep(wait)
        if not S.known:  # база пустая (диск стёрт, а восстановить не вышло) — не затираем хорошую копию пустой
            continue
        if S.backup_mark is not None and db.changes() == S.backup_mark:
            continue  # с прошлой копии ничего не менялось
        try:
            await backup_once(bot)
        except Exception:
            log.exception("Не удалось отправить автокопию БД")
            db.kv_set("last_backup", time.time() - interval + 600)  # повтор через 10 минут


async def auto_restore(bot: Bot):
    """Если после запуска база пустая (хостинг стёр диск) — достаёт копию из закрепа BACKUP_CHAT."""
    if S.known:
        return  # база на месте; первая копия с закрепом уйдёт сама через минуту после запуска
    try:
        info = await bot.get_chat(BACKUP_CHAT)
        pm = info.pinned_message
        doc = pm.document if pm else None
        if not doc:
            log.info("База пустая, но закреплённой копии в чате %s нет — стартуем с нуля", BACKUP_CHAT)
            return
        if (doc.file_size or 0) > MAX_DB_SIZE:
            raise ValueError("копия слишком большая для скачивания ботом")
        buf = io.BytesIO()
        await bot.download(doc, destination=buf)
        raw = buf.getvalue()
        if raw[:16] != db.SQLITE_MAGIC:
            raise ValueError("закреплённый файл — не база SQLite")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "auto.db")
            Path(path).write_bytes(raw)
            copied = await asyncio.to_thread(db.import_from, path)
        reload_state()
        S.backup_pin = pm.message_id
        S.backup_mark = db.changes()
        when = pm.date.astimezone(TZ).strftime("%d.%m %H:%M")
        log.info("База восстановлена из закрепа (копия от %s): %s", when, copied)
        await bot.send_message(ADMIN_ID, f"♻️ <b>Хостинг стёр базу — я восстановил её сам</b> из копии от {when}.\n"
                               f"Пользователей: {len(S.known)} · с классом: {len(S.users)}\n"
                               "Всё, что изменилось после этой копии, могло потеряться.", parse_mode="HTML")
    except Exception as e:
        log.exception("Авто-восстановление БД не удалось")
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ База пустая, а восстановить из закрепа не вышло: {e}\n"
                                   "Пришли файл .db вручную.")
        except Exception:
            pass


async def restore_db(m: Message, bot: Bot, raw: bytes):
    """Заменяет базу присланным файлом. Старую базу сначала отправляет админу как резерв."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "upload.db")
        Path(path).write_bytes(raw)
        try:
            await asyncio.to_thread(db.check_file, path)
        except ValueError as e:
            return await m.answer(f"❌ Не загрузил: {e}")
        try:
            await send_db(bot, m.chat.id, "💾 Резерв: база, которая была ДО загрузки.")
        except Exception as e:
            return await m.answer(f"❌ Не смог сделать резервную копию текущей БД ({e}). Загрузка отменена.")
        try:
            copied = await asyncio.to_thread(db.import_from, path)
        except Exception as e:
            log.exception("Ошибка загрузки БД")
            return await m.answer(f"❌ Ошибка при загрузке: {e}\nТекущая база не изменена.")
    reload_state()
    await m.answer("✅ <b>База загружена.</b>\n"
                   f"Пользователей в файле: {copied.get('users', 0)} · с классом: {len(S.users)}\n"
                   f"Режим: {S.mode} · файл расписания: {'есть' if S.file else 'нет'}\n/admin", parse_mode="HTML")


def status_text():
    err = html.escape(S.last_error) if S.last_error else "нет"
    return (f"⚙️ <b>Админ-панель</b>\n"
            f"Тех. работы: <b>{'ВКЛ' if S.maintenance else 'выкл'}</b>\n"
            f"Режим: <b>{S.mode}</b> | файл: {'есть' if S.file else 'нет'}\n"
            f"Дата: {html.escape(current()['date'] or '—')}\n"
            f"Классов: {len(current()['classes'])}\n"
            f"Пользователей: {len(S.known)}\n"
            f"Чат для идей: {'настроен ✅' if ideas_chat() else 'не настроен (/ideas_here в группе)'}\n"
            f"Последняя проверка: {S.last_check or '—'}\n"
            f"Ошибка: {err}")


async def open_admin(m: Message):
    if not is_admin(m.from_user):
        return await m.answer("⛔ Нет доступа.")
    await m.answer(status_text(), reply_markup=admin_kb(), parse_mode="HTML")


@router.message(Command("admin"))
async def admin_cmd(m: Message):
    await open_admin(m)


@router.message(Command("stats"))
async def stats_cmd(m: Message):
    if is_admin(m.from_user):
        await m.answer(stats_text(), parse_mode="HTML")


@router.message(F.text == BTN_ADMIN)
async def admin_btn(m: Message):
    await open_admin(m)


@router.callback_query(F.data.startswith("a:"))
async def admin_cb(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user):
        return await cb.answer("⛔ Нет доступа", show_alert=True)
    act = cb.data[2:]
    if act == "ul":
        if not any(u != ADMIN_ID for u in S.users):
            return await cb.answer("Пока никто не выбрал класс", show_alert=True)
        await cb.message.answer(USERS_HELP, reply_markup=users_overview_kb(), parse_mode="HTML")
        return await cb.answer()
    if act.startswith("uc:"):
        cls = next((c for c in set(S.users.values()) if cid(c) == act[3:]), None)
        if cls is None:
            return await cb.answer("Класс не найден (список изменился)", show_alert=True)
        for chunk in users_report([cls]):
            await cb.message.answer(chunk, parse_mode="HTML")
        return await cb.answer()
    if act == "dbget":
        await cb.answer("Готовлю файл…")
        await send_db(bot, cb.from_user.id, "💾 Копия БД. Чтобы восстановить — пришли этот файл боту документом.")
        return
    if act == "dbput":
        await cb.message.answer(
            "📤 <b>Загрузка БД</b>\nПришли файл <code>.db</code> (полученный через «💾 Скачать БД») документом.\n"
            "Текущая база будет заменена; её копию я сначала пришлю тебе сюда как резерв.", parse_mode="HTML")
        return await cb.answer()
    if act == "idea":
        if not ideas_chat():
            return await cb.answer("Сначала настрой группу: добавь бота в группу и отправь там /ideas_here",
                                   show_alert=True)
        n = len([u for u in S.known if u != ADMIN_ID])
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Отправить всем", callback_data="a:idea_go")
        kb.button(text="✖️ Отмена", callback_data="a:idea_no")
        kb.adjust(2)
        await cb.message.answer(f"💡 Разослать приглашение подать идею? Получателей: <b>{n}</b>",
                                reply_markup=kb.as_markup(), parse_mode="HTML")
        return await cb.answer()
    if act == "idea_no":
        await cb.message.delete()
        return await cb.answer("Отменено")
    if act == "idea_go":
        await cb.answer("Рассылаю…")
        await safe_edit(cb, "⏳ Рассылаю приглашение…")
        ok, total = await broadcast_idea(bot)
        return await safe_edit(cb, f"✅ Приглашение доставлено: {ok} из {total}")
    if act == "maint":
        set_maintenance(not S.maintenance)
        if not S.maintenance:
            await notify_changes(bot)  # разослать то, что накопилось за время работ
    elif act == "stats":
        await cb.message.answer(stats_text(), parse_mode="HTML")
    elif act == "say":
        await cb.message.answer(SAY_HELP, parse_mode="HTML")
    elif act == "all":
        sch = current()
        for chunk in format_all(sch["date"], sch["classes"]):
            await cb.message.answer(chunk, parse_mode="HTML")
    elif act == "upload":
        await cb.message.answer("Пришли .json-файл документом (формат — кнопка «Скачать шаблон»).")
    elif act == "tpl":
        if not TEST_FILE.exists():
            return await cb.answer("Файл test_schedule.json не найден рядом с ботом", show_alert=True)
        await cb.message.answer_document(BufferedInputFile(TEST_FILE.read_bytes(), "schedule_template.json"))
    elif act == "test":
        if not TEST_FILE.exists():
            return await cb.answer("Файл test_schedule.json не найден рядом с ботом", show_alert=True)
        set_file(load_file_schedule(TEST_FILE.read_bytes()))
        set_mode("file")
        await notify_changes(bot)
    elif act == "mode":
        if S.mode == "site" and not S.file:
            return await cb.answer("Сначала загрузи файл", show_alert=True)
        set_mode("file" if S.mode == "site" else "site")
        await notify_changes(bot)
    elif act == "check":
        await fetch_site()
        await notify_changes(bot)
    elif act == "del":
        set_file(None)
        set_mode("site")
        await notify_changes(bot)
    await safe_edit(cb, status_text(), admin_kb())
    await cb.answer("Готово")


# ---------- файлы от админа ----------
@router.message(F.document)
async def got_file(m: Message, bot: Bot):
    if not is_admin(m.from_user):
        return
    size = m.document.file_size or 0
    if size > MAX_DB_SIZE:
        return await m.answer("Файл слишком большой (лимит Telegram для ботов — 20 МБ).")
    buf = io.BytesIO()
    await bot.download(m.document, destination=buf)
    raw = buf.getvalue()
    if raw[:16] == db.SQLITE_MAGIC:  # это база данных, а не расписание
        return await restore_db(m, bot, raw)
    if len(raw) > 1_000_000:
        return await m.answer("Файл расписания слишком большой.")
    try:
        set_file(load_file_schedule(raw))
    except Exception as e:
        return await m.answer(f"❌ Не смог разобрать файл: {e}")
    set_mode("file")
    await notify_changes(bot)
    await m.answer(f"✅ Файл загружен: классов — {len(S.file['classes'])}. Режим: файл.\n/admin")


# ---------- идеи ----------
def ideas_chat():
    """id группы, куда складываются идеи (из БД, иначе из переменной окружения)."""
    cid_ = db.kv_get("ideas_chat")
    if cid_:
        return int(cid_)
    return int(IDEAS_CHAT_ENV) if IDEAS_CHAT_ENV else None


def idea_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="💡 Подать идею", callback_data="idea:new")
    return kb.as_markup()


async def broadcast_idea(bot: Bot):
    """Шлёт всем пользователям сообщение с кнопкой «Подать идею»."""
    ids = [u for u in S.known if u != ADMIN_ID]
    ok = 0
    for uid in ids:
        try:
            await safe_call(bot.send_message, uid,
                            "💡 <b>Есть идея?</b>\n\nНажмите на кнопку снизу, чтобы подать идею 👇",
                            reply_markup=idea_kb(), parse_mode="HTML")
            ok += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            log.warning("Приглашение к идее: не доставлено %s: %s", uid, e)
    inc("idea_broadcast")
    return ok, len(ids)


@router.message(Command("ideas_here"))
async def ideas_here(m: Message):
    """Админ отправляет эту команду в группе — бот запоминает её как чат для идей."""
    if not is_admin(m.from_user):
        return
    if m.chat.type == "private":
        return await m.answer("Эту команду нужно отправить в группе: создай группу, добавь туда бота "
                              "и напиши в ней /ideas_here")
    db.kv_set("ideas_chat", m.chat.id)
    await m.answer("✅ Готово! Идеи от пользователей будут приходить сюда.")


@router.callback_query(F.data == "idea:new")
async def idea_new(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data="idea:cancel")
    msg = await bot.send_message(uid, "✍️ <b>Напиши свою идею</b> одним сообщением — я передам её администрации.",
                                 reply_markup=kb.as_markup(), parse_mode="HTML")
    remember_ui(uid, msg)
    S.idea_wait[uid] = time.time()
    await cb.answer()


@router.callback_query(F.data == "idea:cancel")
async def idea_cancel(cb: CallbackQuery):
    S.idea_wait.pop(cb.from_user.id, None)
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.answer("Отменено")


def _waiting_idea(m: Message) -> bool:
    ts = S.idea_wait.get(m.from_user.id)
    return bool(ts) and time.time() - ts < IDEA_WAIT_SEC


@router.message(F.text, F.chat.type == "private", ~F.text.startswith("/"), _waiting_idea)
async def idea_text(m: Message, bot: Bot):
    u, text = m.from_user, m.text.strip()
    chat = ideas_chat()
    if not chat:
        S.idea_wait.pop(u.id, None)
        return await m.answer("😕 Приём идей сейчас недоступен, попробуй позже.")
    if len(text) > IDEA_MAX_LEN:
        return await m.answer(f"Слишком длинно ({len(text)} симв.). Сократи до {IDEA_MAX_LEN} и отправь ещё раз.")
    cls = S.users.get(u.id)
    who = f'<a href="tg://user?id={u.id}">{html.escape(u.full_name or "без имени")}</a>'
    if u.username:
        who += f" (@{html.escape(u.username)})"
    try:
        await safe_call(bot.send_message, chat,
                        f"💡 <b>Новая идея</b>\n\n{html.escape(text)}\n\n"
                        f"👤 {who}\n🎓 Класс: {html.escape(cls) if cls else 'не выбран'}\n🆔 <code>{u.id}</code>",
                        parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось отправить идею в чат %s: %s", chat, e)
        return await m.answer("😕 Не получилось отправить идею. Попробуй ещё раз чуть позже.")
    inc("ideas")
    await send_ui(bot, u.id, "✅ <b>Спасибо!</b> Твоя идея отправлена 🙌", parse_mode="HTML")


@router.message(F.text, F.chat.type == "private")
async def fallback(m: Message, bot: Bot):
    """Всё, что не распознано: подсказываем про кнопки (админский /say и т.п. обработаны выше)."""
    await send_menu(bot, m.from_user, "Не понял 🤔\n\nПользуйся кнопками внизу 👇", forget=True)


@router.errors()
async def on_error(event):
    log.exception("Ошибка в обработчике: %s", event.exception)
    return True


# ---------- запуск ----------
async def health_server():
    port = os.getenv("PORT")  # нужен Render/Koyeb и т.п.
    if not port:
        return
    app = web.Application()
    async def ok(_):
        return web.Response(text="ok")

    app.router.add_get("/", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()


async def main():
    load_state()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await health_server()
    await auto_restore(bot)
    tasks = [asyncio.create_task(poll_loop(bot)), asyncio.create_task(backup_loop(bot))]
    try:
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
