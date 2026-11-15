"""Школьный бот №34: расписание уроков с сайта школы.
Запуск: python bot.py   (переменные окружения — в .env, образец в .env.example)

Проект из трёх файлов:
  bot.py       — всё, что связано с Telegram: настройки, состояние, интерфейс, обработчики, запуск
  schedule.py  — парсинг сайта, слияние расписаний, текстовый вывод и картинка (без aiogram)
  db.py        — SQLite
"""
import asyncio
import hashlib
import html
import io
import json
import logging
import os
import tempfile
import threading
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, ChatMemberUpdated, ErrorEvent, InlineQuery,
                           InlineQueryResultArticle, InlineQueryResultCachedPhoto, InputTextMessageContent,
                           Message, ReplyKeyboardMarkup)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiohttp import web

import db
from schedule import (class_date, class_hash, class_sort_key, find_conflicts, format_all, format_text,
                      grade_of, grades_range, load_file_schedule, merge_schedules, norm_class,
                      live_lesson, parse_date, parse_site, render_image, short_date, visible)


# ==========================================================================
# Настройки: переменные окружения, константы, кнопки, звонки
# ==========================================================================

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"❌ Не задана переменная окружения {name}. Скопируй .env.example в .env и заполни его.")
    return value


ADMIN_CONTACT = (os.getenv("ADMIN_CONTACT") or "").strip()  # необязательно: @username админа, куда писать про отвязку класса

BOT_TOKEN = _required("BOT_TOKEN")
try:
    ADMIN_ID = int(_required("ADMIN_ID"))
except ValueError:
    raise SystemExit("❌ ADMIN_ID должен быть числом (твой Telegram id).")

URL = os.getenv("SCHEDULE_URL",
                "https://school34-ku.ru/raspisanie-urokov-grafik-konsultatsij/godovoj-kalendarnyj-uchebnyj-grafik-2")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))           # как часто смотреть сайт, сек (страница не менялась — разбор пропускается)
BROADCAST_RATE = float(os.getenv("BROADCAST_RATE", "25"))         # сообщений в секунду при рассылке (лимит Telegram — около 30)
IMG_CACHE_MAX = 256                                               # сколько готовых картинок держим в памяти
PHOTO_IDS_MAX = 2000                                              # сколько file_id картинок помним
PICK_REMIND_SEC = int(os.getenv("PICK_REMIND_MIN", "120")) * 60   # как часто напоминать админу про выбор даты

# Куда слать и где закреплять копию БД. Лучше отдельная приватная группа, где бот — админ.
BACKUP_CHAT = int(os.getenv("BACKUP_CHAT_ID") or ADMIN_ID)
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "1" if os.getenv("BACKUP_CHAT_ID") else "24"))
# Куда бот временно загружает картинки для inline-режима, чтобы получить их file_id (сообщение сразу удаляется).
INLINE_STORAGE_ENV = os.getenv("INLINE_STORAGE_CHAT_ID")      # необязательно; по умолчанию — личка админа

# Защита от «сломавшегося» сайта: подозрительные данные не публикуются без подтверждения админа
SANITY_MIN_CLASSES = 8        # с какого числа классов в текущем расписании проверять «резкое падение»
SANITY_DROP = 0.5             # новых классов меньше этой доли от прежних — подозрительно
SANITY_MIN_LESSONS = 40       # то же для числа уроков
SANITY_LESSONS_DROP = 0.4
ALERT_COOLDOWN = 6 * 3600     # не чаще раза в 6 часов писать админу об одной и той же проблеме
SITE_DOWN_ALERT_SEC = 30 * 60  # сайт недоступен/не читается дольше — сообщить админу
CHAT_CMD_COOLDOWN = 15        # секунд между командами расписания в одном классном чате
INLINE_MAX_CLASSES = 30       # сколько классов параллели показывать в inline-результатах
IDEAS_CHAT_ENV = os.getenv("IDEAS_CHAT_ID")      # необязательно; обычно задаётся командой /ideas_here
IDEA_WAIT_SEC = 600                              # сколько ждём текст идеи после нажатия кнопки
IDEA_MAX_LEN = 2000
MAX_DB_SIZE = 20 * 1024 * 1024                   # лимит Telegram на скачивание файла ботом
TEST_FILE = Path(__file__).with_name("test_schedule.json")

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.getenv("SCHOOL_TZ", "Asia/Yekaterinburg"))
except Exception:  # нет tzdata (например, Windows без пакета tzdata)
    TZ = timezone(timedelta(hours=5))


def now_local() -> datetime:
    return datetime.now(TZ)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("school_bot")

# ---------- кнопки главного меню ----------
BTN_SCHEDULE = "📝 Расписание"
BTN_IMAGE = "🖼 Картинкой"
BTN_LEFT = "⏰ До звонка"
BTN_BELLS = "🔔 Звонки"
BTN_SETTINGS = "⚙️ Настройки"
BTN_ADMIN = "🛠 Админ-панель"
# Старые подписи: у кого клавиатура ещё не обновилась, кнопки продолжают работать.
BTN_BELLS_ALL = {BTN_BELLS, "🔔 Расписание звонков"}
BTN_SETTINGS_ALL = {BTN_SETTINGS, "🔄 Сменить класс"}

# ---------- звонки ----------
BELLS_WEEKDAY = [("8.30", "9.15"), ("9.25", "10.10"), ("10.25", "11.10"), ("11.25", "12.10"), ("12.25", "13.10"),
                 ("13.25", "14.10"), ("14.20", "15.05"), ("15.15", "16.00"), ("16.10", "16.55")]
BELLS_SAT = [("8.30", "9.15"), ("9.20", "10.05"), ("10.10", "10.55"), ("11.10", "11.55"), ("12.00", "12.45"),
             ("12.50", "13.35")]

BELLS_TEXT = """🔔 <b>Расписание звонков</b>

<b>Понедельник – пятница</b>
1️⃣ 8.30 – 9.15  <i>(10 мин)</i>
2️⃣ 9.25 – 10.10  <i>(15 мин)</i>
3️⃣ 10.25 – 11.10  <i>(15 мин)</i>
4️⃣ 11.25 – 12.10  <i>(15 мин)</i>
5️⃣ 12.25 – 13.10  <i>(15 мин)</i>
6️⃣ 13.25 – 14.10  <i>(10 мин)</i>
7️⃣ 14.20 – 15.05  <i>(10 мин)</i>
8️⃣ 15.15 – 16.00  <i>(10 мин)</i>
9️⃣ 16.10 – 16.55

<b>Суббота</b>
1️⃣ 8.30 – 9.15  <i>(5 мин)</i>
2️⃣ 9.20 – 10.05  <i>(5 мин)</i>
3️⃣ 10.10 – 10.55  <i>(15 мин)</i>
4️⃣ 11.10 – 11.55  <i>(5 мин)</i>
5️⃣ 12.00 – 12.45  <i>(5 мин)</i>
6️⃣ 12.50 – 13.35

🍽 <b>Питание (пн–пт)</b>
3 урок: 5абвгдек, 6авл
4 урок: 7абвгд, 8абв
5 урок: 8е, 6абвгд, 10а, 11аб
6 урок: 5к, 6бгдекл, 8гд

🍽 <b>Питание (суббота)</b>
3 урок: 9абвгд, 10а, 11аб"""


# ==========================================================================
# Состояние бота: память + SQLite, публикация расписания
# ==========================================================================

class S:
    """Единый объект состояния (используется как пространство имён, экземпляры не создаются)."""
    site_all = []             # все расписания, найденные на сайте (по одному на дату)
    site = {"date": "", "classes": {}}   # то, что реально показывается ученикам из сайта (после выбора админа)
    site_choice = None        # {"keys": [...], "pick": ключ даты | "keep"} — выбор админа при нескольких расписаниях
    site_pending = False      # на сайте несколько расписаний, а админ ещё не выбрал
    site_prompt = None        # {"fp": отпечаток, "msg": id сообщения админу, "ts": когда отправлено}
    file = None               # расписание из файла админа
    mode = "site"             # "site" | "file"
    maintenance = False       # тех. работы
    users = {}                # user_id -> класс
    prefs = {}                # user_id -> {"notify": 0/1, "notify_img": 0/1, "theme": 0/1}
    seen = {}                 # user_id -> хэш расписания, которое он уже получил
    known = {}                # user_id -> {"first", "last", "username", "name"} (без админа)
    archive = {}              # 'YYYY-MM-DD' -> {"date", "classes"} (хранится 2 недели)
    stats = Counter()
    started = time.time()
    last_check = None
    last_error = None
    page_sig = None          # отпечаток последней разобранной страницы сайта (None — разбирать заново)
    ui_messages = {}          # user_id -> set(message_id) «экранов» бота, которые стираем при переходе
    menu_msg = {}             # user_id -> id сообщения, на котором висит меню-клавиатура
    backup_pin = None         # id закреплённого сообщения с последней копией БД
    backup_mark = None        # db.changes() на момент последней копии
    idea_wait = {}            # user_id -> время нажатия «Подать идею»
    class_chats = {}          # chat_id группы -> {"cls": класс, "seen": хэш, "img": 0/1, "title": название}
    chat_last = {}            # chat_id -> время последней команды расписания (антифлуд)
    suspect = None            # подозрительные данные сайта, ждущие решения админа: {"schedules", "reason", "sig"}
    alerts = {}               # вид тревоги -> когда последний раз писали админу
    fail_since = None         # с какого момента сайт не читается подряд


PREF_DEFAULTS = {"notify": 1, "notify_img": 0, "theme": 0}   # theme: 0 светлая, 1 тёмная


# ---------- загрузка ----------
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
    S.site = db.kv_get("site", {"date": "", "classes": {}})
    S.site_all = db.kv_get("site_all", [])
    S.site_choice = db.kv_get("site_choice")
    S.site_prompt = db.kv_get("site_prompt")
    S.archive = db.kv_get("archive", {})
    S.class_chats = {int(k): v for k, v in db.kv_get("class_chats", {}).items()}
    S.suspect = None
    S.page_sig = None  # данные в памяти заменились — следующая проверка сайта разберёт страницу заново
    S.ui_messages = {int(k[3:]): set(v) for k, v in db.kv_items("ui:")}
    old_ui = db.kv_get("ui_messages")  # миграция со старого формата (один большой JSON)
    if old_ui:
        for k, v in old_ui.items():
            S.ui_messages.setdefault(int(k), set()).update(v)
            db.kv_set(f"ui:{k}", sorted(S.ui_messages[int(k)]))
        db.kv_set("ui_messages", None)
    if S.mode == "file" and not S.file:
        S.mode = "site"
    apply_site()
    log.info("Загружено из БД: пользователей %d, с классом %d, режим %s, тех.работы %s",
             len(S.known), len(S.users), S.mode, S.maintenance)


# ---------- мелочи ----------
def is_admin(user) -> bool:
    return bool(user) and user.id == ADMIN_ID


def pref(uid, key) -> int:
    return S.prefs.get(uid, {}).get(key, PREF_DEFAULTS[key])


def set_pref(uid, key, value):
    S.prefs.setdefault(uid, {})[key] = int(value)
    db.save_pref(uid, key, value)


def inc(name):
    S.stats[name] += 1
    db.inc_stat(name)


def ideas_chat():
    """id группы, куда складываются идеи (из БД, иначе из переменной окружения)."""
    saved = db.kv_get("ideas_chat")
    if saved:
        return int(saved)
    return int(IDEAS_CHAT_ENV) if IDEAS_CHAT_ENV else None


def current() -> dict:
    """Расписание, которое сейчас видят ученики."""
    return S.file if (S.mode == "file" and S.file) else S.site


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


# ---------- архив: расписание по датам (для «До звонка») ----------
def archive_current():
    """Запоминает действующее расписание под его датой, чтобы «До звонка» знал уроки на каждый день.
    Если у классов разные даты — раскладывает по своим дням."""
    sch, today = current(), now_local().date()
    by_day = {}
    for cls, lessons in sch.get("classes", {}).items():
        label = class_date(sch, cls)
        d = parse_date(label, today)
        if d:
            by_day.setdefault(d.isoformat(), {"date": label, "classes": {}})["classes"][cls] = lessons
    changed = False
    for key, entry in by_day.items():
        old = S.archive.get(key)
        merged = {"date": entry["date"], "classes": {**(old["classes"] if old else {}), **entry["classes"]}}
        if old != merged:
            S.archive[key] = merged
            changed = True
    limit = (today - timedelta(days=14)).isoformat()
    for k in [k for k in S.archive if k < limit]:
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


# ---------- несколько расписаний на сайте ----------
def conflicts() -> dict:
    """Классы, у которых на сайте больше одного расписания -> {класс: [ключи]}."""
    return find_conflicts(S.site_all)


def valid_pick():
    """Ключ выбранной админом даты (или 'keep'), если выбор ещё актуален для нынешнего набора расписаний."""
    ch = S.site_choice
    keys = sorted(s["key"] for s in S.site_all)
    if ch and ch.get("keys") == keys and (ch.get("pick") == "keep" or ch.get("pick") in keys):
        return ch["pick"]
    return None


def set_site_schedules(schedules: list):
    """Новые данные с сайта -> сохранить и пересобрать то, что видят ученики."""
    if schedules != S.site_all:
        S.site_all = schedules
        db.kv_set("site_all", schedules)
    apply_site()


def apply_site():
    """Собирает S.site из S.site_all с учётом выбора админа. Если есть пересекающиеся классы и выбора нет —
    эти классы остаются как были (S.site_pending=True), остальные обновляются сразу."""
    if not S.site_all:
        S.site_pending = False
        return
    pick = valid_pick()
    S.site_pending = bool(conflicts()) and pick is None
    real_pick = pick if pick != "keep" else None
    new = merge_schedules(S.site_all, real_pick, fallback=S.site)
    if new != S.site:
        S.site = new
        db.kv_set("site", new)
    archive_current()


def choose_schedule(pick: str):
    """Админ выбрал дату (ключ расписания) или 'keep' — оставить как есть."""
    S.site_choice = {"keys": sorted(s["key"] for s in S.site_all), "pick": pick}
    db.kv_set("site_choice", S.site_choice)
    apply_site()


# ==========================================================================
# Интерфейс: клавиатуры, «экраны», безопасные вызовы Telegram
# ==========================================================================

GRADE_EMOJI = {5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣", 9: "9️⃣", 10: "🔟", 11: "1️⃣1️⃣"}


# ---------- вызовы Telegram ----------
async def safe_call(fn, *args, **kwargs):
    """Вызов Telegram API; при флуд-лимите ждёт и повторяет один раз."""
    try:
        return await fn(*args, **kwargs)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await fn(*args, **kwargs)


async def safe_edit(cb: CallbackQuery, text: str, kb=None):
    """Редактирует сообщение; если нельзя (например, это фото) — отправляет новое."""
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


# ---------- экраны ----------
def _take_ui(uid: int) -> list:
    """Забирает из памяти и БД список старых «экранов» пользователя; удалить их — отдельный шаг (_delete_ui)."""
    S.idea_wait.pop(uid, None)  # ушёл в другой раздел — больше не ждём от него идею
    ids = list(S.ui_messages.get(uid, set()))
    if ids:
        S.ui_messages.pop(uid, None)
        db.kv_set(f"ui:{uid}", None)
    return ids


async def _delete_ui(bot: Bot, uid: int, ids: list):
    """Удаляет сообщения одновременно, а не по одному."""
    async def one(mid):
        try:
            await bot.delete_message(uid, mid)
        except TelegramBadRequest:
            pass
        except Exception as e:
            log.debug("Не удалось удалить UI-сообщение %s/%s: %s", uid, mid, e)

    if ids:
        await asyncio.gather(*(one(mid) for mid in ids))


async def forget_ui(uid: int, bot: Bot):
    """Удаляет старые сообщения-интерфейсы бота пользователя."""
    await _delete_ui(bot, uid, _take_ui(uid))


def remember_ui(uid: int, message: Message):
    S.ui_messages.setdefault(uid, set()).add(message.message_id)
    db.kv_set(f"ui:{uid}", sorted(S.ui_messages[uid]))


async def _swap_ui(bot: Bot, uid: int, send, remember: bool = True):
    """Показывает новый экран и убирает предыдущий. Новый уходит ПЕРВЫМ — пользователь ждёт только его,
    а старые сообщения удаляются уже после и параллельно."""
    old = _take_ui(uid)
    try:
        msg = await send()
        if remember:
            remember_ui(uid, msg)
        return msg
    finally:
        await _delete_ui(bot, uid, old)


async def send_ui(bot: Bot, uid: int, text: str, **kwargs):
    """Показывает новый экран и автоматически убирает предыдущий."""
    # Сообщение, к которому привязано меню-клавиатура, удалять нельзя: клиент Telegram (особенно ПК)
    # убирает кнопки вместе с ним. Поэтому такие сообщения не попадают в список «старых экранов».
    keep = isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup)
    return await _swap_ui(bot, uid, lambda: bot.send_message(uid, text, **kwargs), remember=not keep)


async def send_ui_photo(bot: Bot, uid: int, photo, **kwargs):
    """Показывает новый экран-картинку вместо старого."""
    return await _swap_ui(bot, uid, lambda: bot.send_photo(uid, photo, **kwargs))


async def send_menu(bot: Bot, user, text: str, forget: bool = False):
    """Отправляет сообщение, которое держит меню кнопок внизу. Предыдущее такое сообщение убираем только
    ПОСЛЕ того, как появилось новое (меню не пропадает)."""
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


# ---------- главное меню ----------
def main_kb(user):
    kb = ReplyKeyboardBuilder()
    for text in (BTN_SCHEDULE, BTN_IMAGE, BTN_LEFT, BTN_BELLS, BTN_SETTINGS):
        kb.button(text=text)
    if is_admin(user):
        kb.button(text=BTN_ADMIN)
        kb.adjust(2, 2, 2)
    else:
        kb.adjust(2, 2, 1)
    return kb.as_markup(resize_keyboard=True, is_persistent=True, input_field_placeholder="Выбери раздел 👇")


# ---------- выбор класса ----------
def cid(cls: str) -> str:
    """Короткий id для callback_data (лимит Telegram — 64 байта, а названия кириллицей длинные)."""
    return hashlib.md5(cls.encode()).hexdigest()[:8]


def find_class(val: str, classes):
    return next((c for c in classes if cid(c) == val or c == val), None)  # c == val — старые кнопки


def grades_kb():
    grades = sorted({grade_of(c) for c in current()["classes"]})
    kb = InlineKeyboardBuilder()
    for g in grades:
        kb.button(text=f"{GRADE_EMOJI.get(g, g)} классы", callback_data=f"g:{g}")
    kb.adjust(3)
    return kb.as_markup()


def classes_kb(grade: int):
    """Классы одной параллели: короткие — по 4 в ряд, длинные (с профилем) — по одному."""
    classes = sorted((c for c in current()["classes"] if grade_of(c) == grade), key=class_sort_key)
    kb = InlineKeyboardBuilder()
    sizes, run = [], 0

    def flush():
        nonlocal run
        sizes.extend([4] * (run // 4) + ([run % 4] if run % 4 else []))
        run = 0

    for c in classes:
        kb.button(text=c, callback_data=f"c:{cid(c)}")
        if len(c) > 5:
            flush()
            sizes.append(1)
        else:
            run += 1
    flush()
    kb.button(text="⬅️ К параллелям", callback_data="chg")
    sizes.append(1)
    kb.adjust(*sizes)
    return kb.as_markup()


async def ask_grade(m: Message, bot: Bot, prefix: str = ""):
    if not current()["classes"]:
        return await send_ui(bot, m.from_user.id, "Расписание ещё не загружено, попробуйте через минуту 🙏")
    await send_ui(bot, m.from_user.id, prefix + "🎓 <b>Выбери параллель:</b>", reply_markup=grades_kb(), parse_mode="HTML")


# ---------- настройки ----------
def settings_text(uid) -> str:
    cls = S.users.get(uid)
    return ("⚙️ <b>Настройки</b>\n\n"
            f"🎓 Класс: <b>{html.escape(cls) if cls else 'не выбран'}</b>\n"
            f"🔔 Уведомления: <b>{'включены' if pref(uid, 'notify') else 'выключены'}</b>\n"
            f"📨 Уведомления приходят: <b>{'картинкой' if pref(uid, 'notify_img') else 'текстом'}</b>\n"
            f"🎨 Тема картинки: <b>{'тёмная' if pref(uid, 'theme') else 'светлая'}</b>\n\n"
            "📣 <i>Важные сообщения от администрации отключить нельзя.</i>")


def settings_kb(uid):
    img = pref(uid, "notify_img")
    kb = InlineKeyboardBuilder()
    kb.button(text="🎓 Сменить класс", callback_data="chg")
    kb.button(text="🔔 Уведомления: включены ✅" if pref(uid, "notify") else "🔕 Уведомления: выключены",
              callback_data="s:notify")
    kb.button(text=("" if img else "✅ ") + "📝 Текстом", callback_data="s:fmt_text")
    kb.button(text=("✅ " if img else "") + "🖼 Картинкой", callback_data="s:fmt_img")
    dark = pref(uid, "theme")
    kb.button(text=("" if dark else "✅ ") + "☀️ Светлая", callback_data="s:theme_light")
    kb.button(text=("✅ " if dark else "") + "🌙 Тёмная", callback_data="s:theme_dark")
    kb.adjust(1, 1, 2, 2)
    return kb.as_markup()


# ==========================================================================
# «До звонка»
# ==========================================================================

WEEKDAYS = ["понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье"]
WEEKDAYS_NOM = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
              "октября", "ноября", "декабря"]


def _min(t: str) -> int:
    h, m = t.split(".")
    return int(h) * 60 + int(m)


def _fmt_left(mins: int) -> str:
    h, m = divmod(mins, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин"


def bells_for(d) -> list:
    return BELLS_SAT if d.weekday() == 5 else BELLS_WEEKDAY


def day_countdown(lessons: list, now: datetime):
    """Отсчёт внутри сегодняшнего дня -> (текст, закончено). закончено=True: уроков нет или уже кончились."""
    bells = bells_for(now)
    t = now.hour * 60 + now.minute
    subj = {l["n"]: l["subject"] for l in visible(lessons) if 1 <= l["n"] <= len(bells)}
    if not subj:
        return None, True

    def name(i):
        return html.escape(subj[i]) if subj.get(i) not in (None, "", "---") else "окно"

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
                return text + f"\n\n<i>По расписанию: {html.escape(class_date(sch, cls))}</i>"
            intro = ("🎉 Твои уроки на сегодня закончились. Свобода!" if visible(lessons)
                     else "🎉 Сегодня у твоего класса нет уроков!")
    for k in range(1, 8):
        d = today + timedelta(days=k)
        nsch = schedule_for(d)
        nl = nsch["classes"].get(cls) if nsch else None
        if nl is None or not visible(nl):
            continue
        firsts = [l["n"] for l in visible(nl) if 1 <= l["n"] <= len(bells_for(d))]
        start = f" Первый урок в {bells_for(d)[min(firsts) - 1][0]}." if firsts else ""
        label = "Завтра" if k == 1 else f"В {WEEKDAYS[d.weekday()]}"
        return (f"{head}{intro}\n\n📆 {label}, {d.day} {MONTHS_GEN[d.month - 1]} ({WEEKDAYS_NOM[d.weekday()]}).{start}\n\n"
                + format_text(cls, class_date(nsch, cls), nl))
    return (f"{head}{intro}\n\nРасписание на завтра ещё не опубликовано — "
            f"как только оно появится, я пришлю уведомление 🔔")


_img_cache = OrderedDict()    # ключ картинки -> готовые JPEG-байты
_img_lock = threading.Lock()  # render_for вызывается из потоков
_photo_ids = OrderedDict()    # ключ картинки -> file_id в Telegram: повторная отправка без загрузки файла
_photo_pending = {}           # ключ -> Future: кто-то уже рисует и грузит такую же картинку


def _image_plan(uid: int, cls: str, date: str, lessons: list, live_on: bool = True, dark=None):
    """Всё, от чего зависит вид картинки -> (ключ для кэша, тёмная ли тема, подсветка урока, звонки).
    live_on=False — без подсветки текущего урока (для картинок, которые останутся в чате надолго);
    dark — тема явно (иначе тема ученика uid)."""
    now = now_local()
    day = parse_date(date, now.date())
    bells = bells_for(day or now.date())
    live = None
    if live_on and day == now.date():
        live = live_lesson(lessons, [(_min(a), _min(b)) for a, b in bells], now.hour * 60 + now.minute)
    dark = bool(pref(uid, "theme")) if dark is None else bool(dark)
    return (cls, class_hash(date, lessons), dark, live, bells is BELLS_SAT), dark, live, bells


def image_key(uid: int, cls: str, date: str, lessons: list, live_on: bool = True, dark=None):
    return _image_plan(uid, cls, date, lessons, live_on, dark)[0]


def render_for(uid: int, cls: str, date: str, lessons: list, live_on: bool = True, dark=None) -> bytes:
    """Картинка расписания для конкретного ученика: его тема, время уроков из расписания звонков
    и подсветка текущего урока (только если это расписание на сегодня).
    Готовые картинки кэшируются: у всех из одного класса с одной темой она одинаковая."""
    key, dark, live, bells = _image_plan(uid, cls, date, lessons, live_on, dark)
    with _img_lock:
        img = _img_cache.get(key)
        if img is not None:
            _img_cache.move_to_end(key)
            return img
    times = {i: f"{a.replace('.', ':')}–{b.replace('.', ':')}" for i, (a, b) in enumerate(bells, 1)}
    img = render_image(cls, date, lessons, dark=dark, live=live, times=times)
    with _img_lock:
        _img_cache[key] = img
        while len(_img_cache) > IMG_CACHE_MAX:
            _img_cache.popitem(last=False)
    return img


def _remember_photo(key, msg):
    photos = getattr(msg, "photo", None)
    if photos:
        _photo_ids[key] = photos[-1].file_id
        _photo_ids.move_to_end(key)
        while len(_photo_ids) > PHOTO_IDS_MAX:
            _photo_ids.popitem(last=False)


async def send_schedule_photo(bot: Bot, uid: int, cls: str, date: str, lessons: list, live_on: bool = True,
                              dark=None, **kwargs):
    """Отправляет картинку расписания. Первому ученику с такой картинкой — рисуем и загружаем; всем следующим
    (и тем, кто попросил одновременно с ним) шлём по file_id: без рисования и без загрузки файла."""
    key = image_key(uid, cls, date, lessons, live_on, dark)
    for _ in range(3):
        fid = _photo_ids.get(key)
        if fid is None:
            pending = _photo_pending.get(key)
            if pending is None:
                break                                  # такой картинки ещё нет и никто её не делает — делаем сами
            fid = await asyncio.shield(pending)        # ждём того, кто уже делает и грузит такую же
            if fid is None:
                continue                               # у него не вышло (например, заблокировал бота) — пробуем сами
        try:
            return await safe_call(bot.send_photo, uid, fid, **kwargs)
        except TelegramBadRequest as e:
            if "file" not in str(e).lower():
                raise
            _photo_ids.pop(key, None)                  # file_id не подошёл — загрузим файл заново
    leader = key not in _photo_pending
    pending = asyncio.get_running_loop().create_future()
    if leader:
        _photo_pending[key] = pending
    try:
        img = await asyncio.to_thread(render_for, uid, cls, date, lessons, live_on, dark)
        msg = await safe_call(bot.send_photo, uid, BufferedInputFile(img, "schedule.jpg"), **kwargs)
        _remember_photo(key, msg)
        return msg
    finally:
        if leader:
            _photo_pending.pop(key, None)
            pending.set_result(_photo_ids.get(key))    # ждущие получат file_id (или None, если не вышло)


def warm_up():
    """Прогрев на старте: шрифты и шапки загружаются при первой картинке — пусть это будет не первый ученик."""
    for dark in (False, True):
        render_image("5а", "Расписание", [{"n": 1, "subject": "Алгебра", "time": ""}], dark=dark)


# ==========================================================================
# Проверка сайта, вопрос админу про дату, уведомления
# ==========================================================================

# ---------- загрузка сайта ----------
_http = None


def http_session():
    """Одна сессия на весь запуск: соединение с сайтом переиспользуется, а не открывается заново при каждой проверке."""
    global _http
    if _http is None or _http.closed:
        _http = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0 (compatible; SchoolScheduleBot/1.0)"},
                                      timeout=aiohttp.ClientTimeout(total=25))
    return _http


async def alert_admin(bot, key: str, text: str, kb=None, cooldown: float = ALERT_COOLDOWN) -> bool:
    """Пишет админу о проблеме; об одной и той же — не чаще раза в cooldown. True — сообщение ушло."""
    if bot is None or time.time() - S.alerts.get(key, 0) < cooldown:
        return False
    S.alerts[key] = time.time()
    try:
        await safe_call(bot.send_message, ADMIN_ID, text, parse_mode="HTML", reply_markup=kb)
        return True
    except Exception as e:
        log.warning("Не удалось написать админу: %s", e)
        return False


def site_metrics(schedules: list) -> tuple:
    """(классов, уроков) во всех расписаниях сайта — по этим числам видно, что страница «сломалась»."""
    classes = {c for sch in schedules for c in sch["classes"]}
    lessons = sum(len(visible(ls)) for sch in schedules for ls in sch["classes"].values())
    return len(classes), lessons


def check_site_sanity(schedules: list):
    """None — данные похожи на правду. Иначе (вид, причина): "empty" — на сайте ничего не нашли, публиковать
    нечего; "drop" — резко меньше классов/уроков, чем было: публикуем только с согласия админа."""
    n_new, l_new = site_metrics(schedules)
    if n_new == 0:
        return "empty", "0 классов"
    n_old, l_old = site_metrics(S.site_all)
    if n_old >= SANITY_MIN_CLASSES and n_new < n_old * SANITY_DROP:
        return "drop", f"классов {n_new} вместо {n_old}"
    if l_old >= SANITY_MIN_LESSONS and l_new < l_old * SANITY_LESSONS_DROP:
        return "drop", f"уроков {l_new} вместо {l_old}"
    return None


def suspect_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Принять новые данные", callback_data="sus:ok")
    kb.button(text="🙈 Игнорировать", callback_data="sus:no")
    kb.adjust(1, 1)
    return kb.as_markup()


async def handle_site_data(bot, schedules: list, sig: str):
    """Новые данные с сайта: нормальные публикуем, подозрительные придерживаем и спрашиваем админа.
    Ученики до решения видят прежнее расписание."""
    verdict = check_site_sanity(schedules)
    if verdict is None:
        S.suspect = None
        S.alerts.pop("empty", None)  # проблема ушла — если вернётся, сообщим сразу
        return set_site_schedules(schedules)
    kind, reason = verdict
    log.warning("Данные сайта не опубликованы (%s): %s", kind, reason)
    if kind == "empty":
        S.suspect = None
        await alert_admin(bot, "empty",
                          "⚠️ <b>Сайт вернул пустое расписание</b>\n\nНашёл 0 классов — похоже, страница изменилась "
                          "или сайт сломан. Ученики продолжают видеть прежнее расписание, а я проверю снова, "
                          "как только страница изменится.")
        return
    S.suspect = {"schedules": schedules, "reason": reason, "sig": sig}
    await alert_admin(bot, f"suspect:{sig}",
                      f"⚠️ <b>Подозрительное обновление сайта</b>\n\nНа сайте {html.escape(reason)}. Возможно, сайт "
                      "сломан или изменилась вёрстка. Ученики пока видят прежнее расписание.\n\nПринять новые данные?",
                      suspect_kb(), cooldown=10 ** 9)


async def site_failing(bot):
    """Сайт не читается: если так дольше SITE_DOWN_ALERT_SEC — один раз предупреждаем админа."""
    now = time.time()
    if S.fail_since is None:
        S.fail_since = now
    elif now - S.fail_since >= SITE_DOWN_ALERT_SEC:
        mins = int((now - S.fail_since) // 60)
        await alert_admin(bot, "down", f"⚠️ <b>Сайт школы не читается уже {mins} мин</b>\n\n"
                                       f"Ошибка: <code>{html.escape(S.last_error or '—')}</code>\n"
                                       "Ученики видят последнее сохранённое расписание.")


async def site_recovered(bot):
    S.fail_since = None
    if bot is not None and S.alerts.pop("down", None):
        try:
            await safe_call(bot.send_message, ADMIN_ID, "✅ Сайт школы снова читается.")
        except Exception as e:
            log.warning("Не удалось написать админу: %s", e)


async def fetch_site(bot=None):
    """Один проход по сайту. bot нужен, чтобы предупредить админа о проблемах (без него — только лог)."""
    try:
        async with http_session().get(URL) as r:
            r.raise_for_status()
            page = await r.text(errors="replace")
        today = now_local().date()
        # дата — часть отпечатка: у дат без года год выбирается по сегодняшнему дню, так что со сменой дня разбираем заново
        sig = hashlib.md5(page.encode("utf-8", "replace")).hexdigest() + today.isoformat()
        if sig != S.page_sig or not S.site_all:  # страница не менялась — разбирать нечего
            try:
                schedules = await asyncio.to_thread(parse_site, page, today)
            except ValueError:  # страница открылась, но ни одного класса на ней не нашли — это «пустые данные»
                schedules = []
            await handle_site_data(bot, schedules, sig)
            S.page_sig = sig
        S.last_error = None
        await site_recovered(bot)
    except Exception as e:
        S.last_error = f"{type(e).__name__}: {e}"
        log.warning("Ошибка проверки сайта: %s", S.last_error)
        await site_failing(bot)
    S.last_check = now_local().strftime("%d.%m %H:%M:%S")


# ---------- несколько расписаний: вопрос админу ----------
def _fingerprint() -> str:
    """Отпечаток ситуации: какие даты на сайте и у каких классов конфликт. Меняется — спрашиваем заново."""
    data = [sorted(s["key"] for s in S.site_all), sorted(conflicts())]
    return hashlib.md5(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def pick_prompt():
    """Текст и кнопки вопроса «какое расписание выкладывать» -> (text, keyboard)."""
    conf, pick = conflicts(), valid_pick()
    options = [s for s in S.site_all if any(c in conf for c in s["classes"])]
    lines = ["🗓 <b>На сайте несколько расписаний</b>", ""]
    for s in S.site_all:
        lines.append(f"📅 <b>{html.escape(short_date(s['date']))}</b> — классы {grades_range(s['classes'])}")
    lines += ["", f"⚠️ Одни и те же классы есть в нескольких расписаниях: <b>{grades_range(conf)}</b> "
                  f"({len(conf)} кл.)."]
    rest = len({c for s in S.site_all for c in s["classes"]} - set(conf))
    if rest:
        lines.append(f"Остальные классы ({rest}) уже опубликованы — им выбор не нужен.")
    if pick == "keep":
        lines += ["", "⏸ Сейчас выбрано: оставить как есть."]
    elif pick:
        lines += ["", f"✅ Сейчас выбрано: <b>{html.escape(short_date(next(s['date'] for s in options if s['key'] == pick)))}</b>"]
    lines += ["", "👇 <b>Какое расписание выложить ученикам этих классов?</b>"]

    kb = InlineKeyboardBuilder()
    for s in options:
        kb.button(text=("✅ " if s["key"] == pick else "📅 ") + f"Выложить на {short_date(s['date'])}",
                  callback_data=f"sp:{cid(s['key'])}")
    kb.button(text="⏸ Оставить как есть", callback_data="sp:keep")
    kb.adjust(1)
    return "\n".join(lines), kb.as_markup()


async def _delete_prompt_message(bot: Bot):
    p = S.site_prompt
    if p and p.get("msg"):
        try:
            await bot.delete_message(ADMIN_ID, p["msg"])
        except Exception:
            pass


async def clear_prompt(bot: Bot):
    """Вопрос больше не нужен (расписание на сайте снова одно) — убираем его у админа."""
    if S.site_prompt:
        await _delete_prompt_message(bot)
        S.site_prompt = None
        db.kv_set("site_prompt", None)


async def send_pick_prompt(bot: Bot) -> bool:
    text, kb = pick_prompt()
    try:
        msg = await bot.send_message(ADMIN_ID, text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось отправить админу вопрос про расписание: %s", e)
        return False
    await _delete_prompt_message(bot)  # старый вопрос убираем только после появления нового
    S.site_prompt = {"fp": _fingerprint(), "msg": msg.message_id, "ts": time.time()}
    db.kv_set("site_prompt", S.site_prompt)
    return True


async def sync_site(bot: Bot, force: bool = False):
    """Если на сайте пересекаются расписания и админ ещё не выбрал — пишет ему (не чаще раза в PICK_REMIND_SEC,
    пока ситуация не изменилась). force=True — спросить сейчас, даже если выбор уже сделан."""
    if not conflicts():
        return await clear_prompt(bot)
    if (S.mode == "file" and not force) or not (S.site_pending or force):
        return
    p = S.site_prompt
    due = force or not p or p.get("fp") != _fingerprint() or time.time() - p.get("ts", 0) > PICK_REMIND_SEC
    if due:
        await send_pick_prompt(bot)


# ---------- уведомления ----------
def mark_seen(uid):
    sch, cls = current(), S.users.get(uid)
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is not None:
        S.seen[uid] = class_hash(class_date(sch, cls), lessons)
        db.save_seen(uid, S.seen[uid])


class _Pace:
    """Не чаще `rate` стартов в секунду: у Telegram лимит на рассылку — около 30 сообщений в секунду."""

    def __init__(self, rate: float):
        self.step, self.next = 1.0 / rate, 0.0

    async def wait(self):
        now = time.monotonic()
        start = max(now, self.next)
        self.next = start + self.step
        if start > now:
            await asyncio.sleep(start - now)


async def fan_out(items, worker, workers: int = 20) -> list:
    """Запускает `await worker(item)` для всех items одновременно (до `workers` штук), но не чаще BROADCAST_RATE
    стартов в секунду. Результаты — в порядке items; упавший воркер даёт None."""
    pace, sem = _Pace(BROADCAST_RATE), asyncio.Semaphore(workers)

    async def run(item):
        async with sem:
            await pace.wait()
            try:
                return await worker(item)
            except Exception:
                log.exception("Сбой при параллельной отправке")
                return None

    return await asyncio.gather(*(run(i) for i in items))


async def _notify_one(bot: Bot, uid: int, cls: str, date: str, lessons: list, h: str):
    if S.seen.get(uid) == h:  # пока стояли в очереди, уже получил (параллельный запуск проверки)
        return
    S.seen[uid] = h  # даже при ошибке, чтобы не слать повторно каждую проверку
    db.save_seen(uid, h)
    if not pref(uid, "notify"):  # уведомления выключены — просто помечаем «получено»
        return
    try:
        if pref(uid, "notify_img"):
            await send_schedule_photo(bot, uid, cls, date, lessons,
                                      caption=f"🔔 <b>Расписание обновилось!</b>\n📅 {html.escape(short_date(date))}",
                                      parse_mode="HTML")
        else:
            await safe_call(bot.send_message, uid,
                            "🔔 <b>Расписание обновилось!</b>\n\n" + format_text(cls, date, lessons),
                            parse_mode="HTML")
        inc("notified")
    except TelegramForbiddenError:
        log.info("Пользователь %s заблокировал бота — уведомление пропущено", uid)
    except Exception as e:
        log.warning("Не отправлено %s: %s", uid, e)


async def notify_changes(bot: Bot):
    """Шлёт обновления тем, у кого расписание класса изменилось. На тех. работах молчит —
    пользователи получат всё после их отключения. Отправка идёт параллельно (в рамках лимита Telegram)."""
    if S.maintenance:
        return
    sch = current()
    per_class = {}  # класс -> (дата, уроки, хэш): считаем один раз на класс, а не на каждого ученика
    todo = []
    for uid, cls in list(S.users.items()):
        if cls not in per_class:
            lessons = sch["classes"].get(cls)
            date = class_date(sch, cls) if lessons is not None else None
            per_class[cls] = None if lessons is None else (date, lessons, class_hash(date, lessons))
        info = per_class[cls]
        if info is None:
            continue
        date, lessons, h = info
        if uid not in S.seen:
            S.seen[uid] = h
            db.save_seen(uid, h)
        elif S.seen[uid] != h:
            if pref(uid, "notify"):
                todo.append((uid, cls, date, lessons, h))
            else:  # уведомления выключены — просто помечаем «получено»
                S.seen[uid] = h
                db.save_seen(uid, h)
    if todo:
        await fan_out(todo, lambda t: _notify_one(bot, *t))
    await notify_class_chats(bot)


async def refresh(bot: Bot):
    """Всё, что нужно сделать после изменения расписания админом (файл, режим, выбор даты)."""
    await sync_site(bot)
    await notify_changes(bot)


async def poll_loop(bot: Bot):
    while True:
        try:
            await fetch_site(bot)
            await refresh(bot)
        except Exception:
            log.exception("Сбой в цикле проверки")
        await asyncio.sleep(CHECK_INTERVAL)


# ==========================================================================
# Копии базы данных и автовосстановление
# ==========================================================================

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
    db.kv_set("last_backup", time.time())
    S.backup_mark = db.changes()  # ПОСЛЕ записи last_backup, иначе следующая проверка «ничего не менялось» всегда ложна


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
        return  # база на месте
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


# ==========================================================================
# Обработчики учеников
# ==========================================================================

user_router = Router(name="user")


# ---------- старт и выбор класса ----------
@user_router.message(CommandStart(), F.chat.type == "private")
async def start(m: Message, bot: Bot):
    cls = S.users.get(m.from_user.id)
    if cls:
        await send_menu(bot, m.from_user,
                        f"👋 <b>Школьный бот №34</b>\n\n🎓 Твой класс: <b>{html.escape(cls)}</b>\n\nВыбери нужный раздел ниже 👇",
                        forget=True)
    else:
        await send_menu(bot, m.from_user, "👋 <b>Школьный бот №34</b>\n\nСначала выбери свой класс 👇", forget=True)
        await ask_grade(m, bot)


@user_router.callback_query(F.data.startswith("g:"))
async def pick_grade(cb: CallbackQuery):
    g = int(cb.data[2:])
    remember_ui(cb.from_user.id, cb.message)
    await asyncio.gather(safe_edit(cb, f"🎓 <b>{g} классы</b>\nВыбери свой класс:", classes_kb(g)), cb.answer())


@user_router.callback_query(F.data.startswith("c:"))
async def pick_class(cb: CallbackQuery, bot: Bot):
    cls = find_class(cb.data[2:], current()["classes"])
    if cls is None:
        await cb.answer("Такого класса уже нет в расписании, выбери заново", show_alert=True)
        return await safe_edit(cb, "🎓 <b>Выбери параллель:</b>", grades_kb())
    uid = cb.from_user.id
    S.users[uid] = cls
    db.save_class(uid, cls)
    mark_seen(uid)
    remember_ui(uid, cb.message)
    await asyncio.gather(safe_edit(cb, f"✅ Класс: <b>{html.escape(cls)}</b>"),
                         send_menu(bot, cb.from_user, "Готово! Выбери раздел ниже 👇"),
                         cb.answer())


@user_router.callback_query(F.data == "chg")
async def change_cb(cb: CallbackQuery):
    remember_ui(cb.from_user.id, cb.message)
    await asyncio.gather(safe_edit(cb, "🎓 <b>Выбери параллель:</b>", grades_kb()), cb.answer())


# ---------- настройки ----------
@user_router.message(F.text.in_(BTN_SETTINGS_ALL))
async def settings_btn(m: Message, bot: Bot):
    uid = m.from_user.id
    await send_ui(bot, uid, settings_text(uid), reply_markup=settings_kb(uid), parse_mode="HTML")


@user_router.callback_query(F.data.startswith("s:"))
async def settings_cb(cb: CallbackQuery):
    uid, act = cb.from_user.id, cb.data[2:]
    if act == "notify":
        on = not pref(uid, "notify")
        set_pref(uid, "notify", on)
        if on:
            mark_seen(uid)  # не присылать то, что изменилось, пока уведомления были выключены
    elif act == "fmt_text":
        set_pref(uid, "notify_img", False)
    elif act == "fmt_img":
        set_pref(uid, "notify_img", True)
    elif act == "theme_light":
        set_pref(uid, "theme", False)
    elif act == "theme_dark":
        set_pref(uid, "theme", True)
    elif act == "fmt":  # кнопка из старых сообщений
        set_pref(uid, "notify_img", not pref(uid, "notify_img"))
    remember_ui(uid, cb.message)
    await asyncio.gather(safe_edit(cb, settings_text(uid), settings_kb(uid)), cb.answer("Сохранено"))


# ---------- расписание ----------
async def send_schedule(m: Message, bot: Bot, as_image: bool):
    uid, cls, sch = m.from_user.id, S.users.get(m.from_user.id), current()
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is None:
        return await ask_grade(m, bot, "Сначала выбери класс 👇\n\n")
    date = class_date(sch, cls)
    mark_seen(uid)
    inc("image" if as_image else "text")
    if as_image:
        await _swap_ui(bot, uid, lambda: send_schedule_photo(
            bot, uid, cls, date, lessons, caption=f"🖼 <b>Расписание {html.escape(cls)}</b>", parse_mode="HTML"))
    else:
        await send_ui(bot, uid, format_text(cls, date, lessons), parse_mode="HTML")


@user_router.message(F.text == BTN_SCHEDULE)
async def btn_text(m: Message, bot: Bot):
    await send_schedule(m, bot, False)


@user_router.message(F.text == BTN_IMAGE)
async def btn_img(m: Message, bot: Bot):
    await send_schedule(m, bot, True)


@user_router.message(F.text == BTN_LEFT)
async def left_btn(m: Message, bot: Bot):
    cls = S.users.get(m.from_user.id)
    if not cls or not current()["classes"]:
        return await ask_grade(m, bot, "Сначала выбери класс 👇\n\n")
    inc("left")
    await send_ui(bot, m.from_user.id, countdown_text(cls), parse_mode="HTML")


@user_router.message(F.text.in_(BTN_BELLS_ALL))
async def bells(m: Message, bot: Bot):
    inc("bells")
    await send_ui(bot, m.from_user.id, BELLS_TEXT, parse_mode="HTML")


# ---------- идеи ----------
@user_router.callback_query(F.data == "idea:new")
async def idea_new(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data="idea:cancel")
    msg = await bot.send_message(uid, "✍️ <b>Напиши свою идею</b> одним сообщением — я передам её администрации.",
                                 reply_markup=kb.as_markup(), parse_mode="HTML")
    remember_ui(uid, msg)
    S.idea_wait[uid] = time.time()
    await cb.answer()


@user_router.callback_query(F.data == "idea:cancel")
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


@user_router.message(F.text, F.chat.type == "private", ~F.text.startswith("/"), _waiting_idea)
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


# ---------- всё остальное (подключается последним) ----------
fallback_router = Router(name="fallback")


@fallback_router.message(F.text, F.chat.type == "private")
async def fallback(m: Message, bot: Bot):
    """Всё, что не распознано: подсказываем про кнопки."""
    await send_menu(bot, m.from_user, "Не понял 🤔\n\nПользуйся кнопками внизу 👇", forget=True)


# ==========================================================================
# Обработчики админа
# ==========================================================================

admin_router = Router(name="admin")

SAY_HELP = ("📣 <b>Рассылка</b>\n"
            "<code>/say all Текст</code> — всем\n"
            "<code>/say 5 Текст</code> — всем пятиклассникам\n"
            "<code>/say 5а Текст</code> — одному классу")
USERS_HELP = ("👥 <b>Кто в каком классе</b>\nВыбери класс (в скобках — сколько человек).\n"
              "Или командой: <code>/users 5а</code> · <code>/users 5</code> (вся параллель)")


# ---------- панель ----------
def admin_kb():
    kb = InlineKeyboardBuilder()
    sizes = [1]
    if S.suspect:  # данные сайта ждут решения — кнопки прямо в панели
        kb.button(text="✅ Принять данные сайта", callback_data="sus:ok")
        kb.button(text="🙈 Игнорировать", callback_data="sus:no")
        sizes = [2, 1]
    kb.button(text=f"🛠 Тех. работы: {'ВКЛ ✅' if S.maintenance else 'выкл'}", callback_data="a:maint")
    kb.button(text="🔄 Проверить сайт", callback_data="a:check")
    if conflicts():
        kb.button(text="🗓 Выбрать дату ❗" if S.site_pending else "🗓 Выбрать дату", callback_data="a:pickdate")
        sizes.append(2)
    else:
        sizes.append(1)
    kb.button(text=f"🔀 Режим: {'ФАЙЛ' if S.mode == 'file' else 'САЙТ'}", callback_data="a:mode")
    kb.button(text="📚 Вся школа", callback_data="a:all")
    kb.button(text="📄 Загрузить .json", callback_data="a:upload")
    kb.button(text="📥 Шаблон", callback_data="a:tpl")
    kb.button(text="🧪 Тестовое", callback_data="a:test")
    kb.button(text="🗑 Удалить файл", callback_data="a:del")
    kb.button(text="📊 Статистика", callback_data="a:stats")
    kb.button(text="👥 Кто в классе", callback_data="a:ul")
    kb.button(text="📣 Рассылка", callback_data="a:say")
    kb.button(text="💡 Идеи", callback_data="a:idea")
    kb.button(text=f"💬 Классные чаты ({len(S.class_chats)})", callback_data="a:chl")
    kb.button(text="💾 Скачать БД", callback_data="a:dbget")
    kb.button(text="📤 Загрузить БД", callback_data="a:dbput")
    sizes += [2] * 6 + [1]
    kb.adjust(*sizes)
    return kb.as_markup()


def _dates_line(sch: dict) -> str:
    dates = list(dict.fromkeys(class_date(sch, c) for c in sch["classes"])) or [sch.get("date", "")]
    return ", ".join(html.escape(short_date(d)) for d in dates if d) or "—"


def status_text():
    sch = current()
    err = html.escape(S.last_error) if S.last_error else "нет"
    lines = ["🛠 <b>Админ-панель</b>", "",
             f"📡 Источник: <b>{'ФАЙЛ' if S.mode == 'file' else 'САЙТ'}</b> · файл: {'есть' if S.file else 'нет'}",
             f"🔧 Тех. работы: <b>{'ВКЛ' if S.maintenance else 'выкл'}</b>",
             f"📅 Сейчас у учеников: {_dates_line(sch)}",
             f"🎓 Классов: {len(sch['classes'])} · 👥 Пользователей: {len(S.known)}",
             f"🕒 Последняя проверка: {S.last_check or '—'}",
             f"⚠️ Ошибка сайта: {err}",
             f"💡 Чат для идей: {'настроен ✅' if ideas_chat() else 'не настроен (/ideas_here в группе)'}",
             f"💬 Классных чатов: {len(S.class_chats)}" + (" (список: /chats)" if S.class_chats else "")]
    if S.suspect:
        lines += ["", f"❗ <b>Подозрительные данные сайта ждут решения:</b> {html.escape(S.suspect['reason'])}. "
                      "Ученики видят прежнее расписание."]
    if len(S.site_all) > 1:
        pick = valid_pick()
        lines += ["", f"🗓 <b>На сайте расписаний: {len(S.site_all)}</b>"]
        lines += [f"• {html.escape(short_date(s['date']))} — классы {grades_range(s['classes'])}" for s in S.site_all]
        if conflicts():
            if S.site_pending:
                lines.append("❗ <b>Жду твой выбор</b> — нажми «Выбрать дату»")
            elif pick == "keep":
                lines.append("⏸ Выбор: оставить как есть")
            else:
                label = next((s["date"] for s in S.site_all if s["key"] == pick), "")
                lines.append(f"✅ Выбрано: {html.escape(short_date(label))}")
    return "\n".join(lines)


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
            f"💬 Классных чатов: {len(S.class_chats)} · команд в них: {S.stats['chat_cmd']}\n"
            f"🔎 Inline-запросов: {S.stats['inline']}\n"
            f"🛠 Отказов на тех. работах: {S.stats['blocked']}\n"
            f"⏱ Бот работает: {up // 3600} ч {up % 3600 // 60} мин\n"
            f"<i>Всё хранится в базе данных и сохраняется после перезапуска.</i>")


async def open_admin(m: Message):
    if not is_admin(m.from_user):
        return await m.answer("⛔ Нет доступа.")
    await m.answer(status_text(), reply_markup=admin_kb(), parse_mode="HTML")


@admin_router.message(Command("admin"))
async def admin_cmd(m: Message):
    await open_admin(m)


@admin_router.message(F.text == BTN_ADMIN)
async def admin_btn(m: Message):
    await open_admin(m)


@admin_router.message(Command("stats"))
async def stats_cmd(m: Message):
    if is_admin(m.from_user):
        await m.answer(stats_text(), parse_mode="HTML")


# ---------- выбор даты, когда на сайте несколько расписаний ----------
@admin_router.callback_query(F.data.startswith("sp:"))
async def pick_schedule(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user):
        return await cb.answer("⛔ Нет доступа", show_alert=True)
    val = cb.data[3:]
    if val == "keep":
        pick, label = "keep", None
    else:
        target = next((s for s in S.site_all if cid(s["key"]) == val), None)
        if target is None:  # пока админ думал, список на сайте изменился
            await cb.answer("Расписания на сайте изменились — присылаю свежий вопрос", show_alert=True)
            return await sync_site(bot, force=True)
        pick, label = target["key"], short_date(target["date"])
    choose_schedule(pick)
    S.site_prompt = None
    db.kv_set("site_prompt", None)
    if label:
        done = f"✅ <b>Опубликовано расписание на {html.escape(label)}</b>\nУченики получают уведомления."
    else:
        done = "⏸ <b>Оставил как есть.</b> Выбрать можно позже: /admin → «Выбрать дату»."
    await safe_edit(cb, done)
    await cb.answer("Готово")
    await notify_changes(bot)


# ---------- рассылка ----------
@admin_router.message(Command("say"))
async def say_cmd(m: Message, bot: Bot):
    """/say all текст | /say 5 текст | /say 5а текст"""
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
    body = "📣 <b>Сообщение от администрации</b>\n\n" + html.escape(text)

    async def send(uid):
        try:
            await safe_call(bot.send_message, uid, body, parse_mode="HTML")
            return True
        except Exception as e:
            log.warning("Рассылка: не доставлено %s: %s", uid, e)
            return False

    ok = sum(1 for r in await fan_out(ids, send) if r)
    inc("broadcast")
    await m.answer(f"✅ Доставлено: {ok} из {len(ids)}")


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
    return sorted(found, key=class_sort_key)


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
    for c in sorted(counts, key=class_sort_key):
        kb.button(text=f"{c} ({counts[c]})", callback_data=f"a:uc:{cid(c)}")
    kb.adjust(3)
    return kb.as_markup()


@admin_router.message(Command("users"))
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


# ---------- идеи ----------
def idea_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="💡 Подать идею", callback_data="idea:new")
    return kb.as_markup()


async def broadcast_idea(bot: Bot):
    """Шлёт всем пользователям сообщение с кнопкой «Подать идею»."""
    ids = [u for u in S.known if u != ADMIN_ID]

    async def send(uid):
        try:
            await safe_call(bot.send_message, uid, "💡 <b>Есть идея?</b>\n\nНажмите на кнопку снизу, чтобы подать идею 👇",
                            reply_markup=idea_kb(), parse_mode="HTML")
            return True
        except Exception as e:
            log.warning("Приглашение к идее: не доставлено %s: %s", uid, e)
            return False

    ok = sum(1 for r in await fan_out(ids, send) if r)
    inc("idea_broadcast")
    return ok, len(ids)


@admin_router.callback_query(F.data.in_({"sus:ok", "sus:no"}))
async def suspect_cb(cb: CallbackQuery, bot: Bot):
    """Решение админа по подозрительным данным сайта."""
    if not is_admin(cb.from_user):
        return await cb.answer("⛔ Нет доступа", show_alert=True)
    sus = S.suspect
    if not sus:
        await safe_edit(cb, "ℹ️ Это уже неактуально: данные на сайте с тех пор изменились.")
        return await cb.answer()
    S.suspect = None
    if cb.data == "sus:ok":
        set_site_schedules(sus["schedules"])
        await safe_edit(cb, "✅ <b>Принял новые данные сайта.</b> Ученики получают обновление.")
        await cb.answer("Готово")
        await refresh(bot)
    else:
        await safe_edit(cb, "🙈 <b>Игнорирую эти данные.</b> Ученики видят прежнее расписание. "
                            "Когда страница на сайте изменится, я проверю её заново.")
        await cb.answer("Ок")


def chats_view():
    """-> (текст, клавиатура) со списком классных чатов; под каждым чатом кнопка «отвязать»."""
    if not S.class_chats:
        return "💬 Классных чатов нет. Добавь бота в группу и напиши там /class 9д", None
    rows = sorted(S.class_chats.items(), key=lambda kv: class_sort_key(kv[1]["cls"]))
    dup = Counter(r["cls"] for _, r in rows)
    lines = [f"💬 <b>Классные чаты ({len(rows)})</b>", ""]
    kb = InlineKeyboardBuilder()
    for chat_id, r in rows:
        title = r.get("title") or "без названия"
        warn = " ⚠️ класс привязан к нескольким чатам" if dup[r["cls"]] > 1 else ""
        lines.append(f"• <b>{html.escape(r['cls'])}</b> — {html.escape(title)} "
                     f"({'картинкой' if r.get('img') else 'текстом'}){warn}")
        kb.button(text=f"🔓 Отвязать {r['cls']} · {title[:24]}", callback_data=f"a:chd:{chat_id}")
    kb.adjust(1)
    lines += ["", "Нажми на чат, чтобы отвязать его от класса. Освободившийся класс можно привязать к другой группе."]
    return "\n".join(lines), kb.as_markup()


@admin_router.message(Command("chats"))
async def chats_cmd(m: Message):
    """Список классных чатов, к которым привязан бот."""
    if not is_admin(m.from_user):
        return
    text, kb = chats_view()
    await m.answer(text, reply_markup=kb, parse_mode="HTML")


async def unbind_by_admin(bot: Bot, chat_id: int) -> bool:
    """Отвязывает чат от класса по решению админа и сообщает об этом в группу."""
    rec = S.class_chats.get(chat_id)
    if rec is None or not unbind_chat(chat_id):
        return False
    try:
        await safe_call(bot.send_message, chat_id,
                        f"ℹ️ Администратор бота отвязал этот чат от класса <b>{html.escape(rec['cls'])}</b>. "
                        "Обновления сюда больше не приходят.\nПривязать заново: <code>/class 9д</code>",
                        parse_mode="HTML")
    except Exception as e:  # бота могли уже выгнать — привязка всё равно снята
        log.info("Не удалось сообщить об отвязке в чат %s: %s", chat_id, e)
    log.info("Админ отвязал чат %s от класса %s", chat_id, rec["cls"])
    return True


@admin_router.message(Command("unbind"))
async def unbind_cmd(m: Message, bot: Bot):
    """/unbind 9д — отвязать класс от группы (если нужно быстро, без панели)."""
    if not is_admin(m.from_user):
        return
    parts = (m.text or "").split(maxsplit=1)
    nc = norm_class(parts[1]) if len(parts) > 1 else None
    if not nc:
        return await m.answer("Напиши класс: <code>/unbind 9д</code>. Все чаты — /chats", parse_mode="HTML")
    ids = [c for c, r in S.class_chats.items() if r["cls"] == nc or r["cls"].startswith(nc + " ")]
    if not ids:
        return await m.answer(f"Класс {html.escape(nc)} ни к какому чату не привязан.")
    for chat_id in ids:
        await unbind_by_admin(bot, chat_id)
    await m.answer(f"✅ Класс {html.escape(nc)} отвязан ({len(ids)}). Теперь его можно привязать к другой группе.")


async def chats_cb(cb: CallbackQuery, bot: Bot, act: str):
    """Кнопки панели про классные чаты: a:chl (список), a:chd:<id> (подтверждение), a:chu:<id> (отвязать)."""
    kind, _, raw = act.partition(":")
    try:
        chat_id = int(raw) if raw else None
    except ValueError:
        return await cb.answer()
    if kind == "chu":
        rec = S.class_chats.get(chat_id)
        done = await unbind_by_admin(bot, chat_id)
        await cb.answer(f"Класс {rec['cls']} отвязан" if done else "Этот чат уже отвязан")
    elif kind == "chd":
        rec = S.class_chats.get(chat_id)
        if rec is None:
            await cb.answer("Этот чат уже отвязан", show_alert=True)
        else:
            kb = InlineKeyboardBuilder()
            kb.button(text="✅ Да, отвязать", callback_data=f"a:chu:{chat_id}")
            kb.button(text="◀️ Назад", callback_data="a:chl")
            kb.adjust(1)
            await safe_edit(cb, f"🔓 Отвязать чат <b>{html.escape(rec.get('title') or 'без названия')}</b> "
                                f"от класса <b>{html.escape(rec['cls'])}</b>?\n\n"
                                "Обновления расписания в этот чат приходить перестанут, в группу придёт уведомление. "
                                "Класс освободится для другой группы.", kb.as_markup())
            return await cb.answer()
    else:
        await cb.answer()
    text, kb = chats_view()
    await safe_edit(cb, text, kb)


@admin_router.message(Command("ideas_here"))
async def ideas_here(m: Message):
    """Админ отправляет эту команду в группе — бот запоминает её как чат для идей."""
    if not is_admin(m.from_user):
        return
    if m.chat.type == "private":
        return await m.answer("Эту команду нужно отправить в группе: создай группу, добавь туда бота "
                              "и напиши в ней /ideas_here")
    db.kv_set("ideas_chat", m.chat.id)
    await m.answer("✅ Готово! Идеи от пользователей будут приходить сюда.")


# ---------- кнопки панели ----------
# Каждое действие получает (cb, bot). Вернуло False — оно само ответило на нажатие и панель обновлять не нужно.
async def _act_maint(cb, bot):
    set_maintenance(not S.maintenance)
    if not S.maintenance:
        await notify_changes(bot)  # разослать то, что накопилось за время работ


async def _act_stats(cb, bot):
    await cb.message.answer(stats_text(), parse_mode="HTML")


async def _act_say(cb, bot):
    await cb.message.answer(SAY_HELP, parse_mode="HTML")


async def _act_all(cb, bot):
    for chunk in format_all(current()):
        await cb.message.answer(chunk, parse_mode="HTML")


async def _act_upload(cb, bot):
    await cb.message.answer("Пришли .json-файл документом (формат — кнопка «Шаблон»).")


async def _act_tpl(cb, bot):
    if not TEST_FILE.exists():
        await cb.answer("Файл test_schedule.json не найден рядом с ботом", show_alert=True)
        return False
    await cb.message.answer_document(BufferedInputFile(TEST_FILE.read_bytes(), "schedule_template.json"))


async def _act_test(cb, bot):
    if not TEST_FILE.exists():
        await cb.answer("Файл test_schedule.json не найден рядом с ботом", show_alert=True)
        return False
    try:
        set_file(load_file_schedule(TEST_FILE.read_bytes()))
    except Exception as e:
        await cb.answer(f"Не разобрал тестовый файл: {e}", show_alert=True)
        return False
    set_mode("file")
    await refresh(bot)


async def _act_mode(cb, bot):
    if S.mode == "site" and not S.file:
        await cb.answer("Сначала загрузи файл", show_alert=True)
        return False
    set_mode("file" if S.mode == "site" else "site")
    await refresh(bot)


async def _act_check(cb, bot):
    await fetch_site(bot)
    await refresh(bot)


async def _act_del(cb, bot):
    set_file(None)
    set_mode("site")
    await refresh(bot)


async def _act_pickdate(cb, bot):
    if not conflicts():
        await cb.answer("Сейчас на сайте нет пересекающихся расписаний", show_alert=True)
        return False
    await sync_site(bot, force=True)


async def _act_ul(cb, bot):
    if not any(u != ADMIN_ID for u in S.users):
        await cb.answer("Пока никто не выбрал класс", show_alert=True)
        return False
    await cb.message.answer(USERS_HELP, reply_markup=users_overview_kb(), parse_mode="HTML")
    await cb.answer()
    return False


async def _act_dbget(cb, bot):
    await cb.answer("Готовлю файл…")
    await send_db(bot, cb.from_user.id, "💾 Копия БД. Чтобы восстановить — пришли этот файл боту документом.")
    return False


async def _act_dbput(cb, bot):
    await cb.message.answer(
        "📤 <b>Загрузка БД</b>\nПришли файл <code>.db</code> (полученный через «💾 Скачать БД») документом.\n"
        "Текущая база будет заменена; её копию я сначала пришлю тебе сюда как резерв.", parse_mode="HTML")
    await cb.answer()
    return False


async def _act_idea(cb, bot):
    if not ideas_chat():
        await cb.answer("Сначала настрой группу: добавь бота в группу и отправь там /ideas_here", show_alert=True)
        return False
    n = len([u for u in S.known if u != ADMIN_ID])
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Отправить всем", callback_data="a:idea_go")
    kb.button(text="✖️ Отмена", callback_data="a:idea_no")
    kb.adjust(2)
    await cb.message.answer(f"💡 Разослать приглашение подать идею? Получателей: <b>{n}</b>",
                            reply_markup=kb.as_markup(), parse_mode="HTML")
    await cb.answer()
    return False


async def _act_idea_no(cb, bot):
    await cb.message.delete()
    await cb.answer("Отменено")
    return False


async def _act_idea_go(cb, bot):
    await cb.answer("Рассылаю…")
    await safe_edit(cb, "⏳ Рассылаю приглашение…")
    ok, total = await broadcast_idea(bot)
    await safe_edit(cb, f"✅ Приглашение доставлено: {ok} из {total}")
    return False


ACTIONS = {
    "maint": _act_maint, "stats": _act_stats, "say": _act_say, "all": _act_all, "upload": _act_upload,
    "tpl": _act_tpl, "test": _act_test, "mode": _act_mode, "check": _act_check, "del": _act_del,
    "pickdate": _act_pickdate, "ul": _act_ul, "dbget": _act_dbget, "dbput": _act_dbput,
    "idea": _act_idea, "idea_no": _act_idea_no, "idea_go": _act_idea_go,
}


@admin_router.callback_query(F.data.startswith("a:"))
async def admin_cb(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user):
        return await cb.answer("⛔ Нет доступа", show_alert=True)
    act = cb.data[2:]
    if act.startswith("uc:"):
        cls = next((c for c in set(S.users.values()) if cid(c) == act[3:]), None)
        if cls is None:
            return await cb.answer("Класс не найден (список изменился)", show_alert=True)
        for chunk in users_report([cls]):
            await cb.message.answer(chunk, parse_mode="HTML")
        return await cb.answer()
    if act == "chl" or act.startswith(("chd:", "chu:")):
        return await chats_cb(cb, bot, act)
    handler = ACTIONS.get(act)
    if handler is None:
        return await cb.answer()
    if await handler(cb, bot) is False:
        return
    await safe_edit(cb, status_text(), admin_kb())
    await cb.answer("Готово")


# ---------- файлы от админа ----------
@admin_router.message(F.document)
async def got_file(m: Message, bot: Bot):
    if not is_admin(m.from_user):
        return
    if (m.document.file_size or 0) > MAX_DB_SIZE:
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
    await refresh(bot)
    await m.answer(f"✅ Файл загружен: классов — {len(S.file['classes'])}. Режим: файл.\n/admin")


# ==========================================================================
# Классные чаты и inline-режим
# ==========================================================================

chat_router = Router(name="chat")
GROUPS = {"group", "supergroup"}


def resolve_class(text: str):
    """'9Д' / '9 д' / '11а' -> ключ класса из текущего расписания. Не нашли или неоднозначно -> None."""
    nc = norm_class(text) if text else None
    if not nc:
        return None
    classes = current()["classes"]
    if nc in classes:
        return nc
    cands = [c for c in classes if c.startswith(nc + " ")]  # '11а' -> '11а гуманитарный профиль'
    return cands[0] if len(cands) == 1 else None


# ---------- классный чат: привязка ----------
def save_class_chats():
    db.kv_set("class_chats", {str(k): v for k, v in S.class_chats.items()})


def bind_chat(chat_id: int, cls: str, title: str):
    old = S.class_chats.get(chat_id) or {}
    S.class_chats[chat_id] = {"cls": cls, "seen": None, "img": old.get("img", 1), "title": title or ""}
    save_class_chats()


def chat_owner(cls: str, exclude: int = None):
    """id чата, к которому уже привязан этот класс (кроме exclude). Один класс — одна группа."""
    return next((c for c, r in S.class_chats.items() if r["cls"] == cls and c != exclude), None)


def unbind_chat(chat_id: int) -> bool:
    if S.class_chats.pop(chat_id, None) is None:
        return False
    save_class_chats()
    return True


def rebind_chat(old_id: int, new_id: int):
    """Группа стала супергруппой — у неё новый id."""
    rec = S.class_chats.pop(old_id, None)
    if rec is not None:
        S.class_chats[new_id] = rec
        save_class_chats()


async def can_manage_chat(bot: Bot, m: Message) -> bool:
    """Привязывать чат к классу может админ бота и администраторы этой группы."""
    if is_admin(m.from_user):
        return True
    if getattr(m, "sender_chat", None) is not None and m.sender_chat.id == m.chat.id:
        return True  # администратор группы пишет анонимно
    try:
        member = await bot.get_chat_member(m.chat.id, m.from_user.id)
    except Exception:
        return False
    return getattr(member, "status", "") in ("creator", "administrator")


def _chat_cooldown_ok(chat_id: int) -> bool:
    now = time.time()
    if now - S.chat_last.get(chat_id, 0) < CHAT_CMD_COOLDOWN:
        return False
    S.chat_last[chat_id] = now
    return True


async def send_class_schedule(bot: Bot, chat_id: int, rec: dict, as_image: bool, prefix: str = ""):
    """Расписание класса в классный чат. -> хэш отправленного расписания (None — класса нет в расписании).
    Картинка без подсветки текущего урока: она останется в чате надолго."""
    cls, sch = rec["cls"], current()
    lessons = sch["classes"].get(cls)
    if lessons is None:
        await safe_call(bot.send_message, chat_id, f"ℹ️ Класса {html.escape(cls)} сейчас нет в расписании.")
        return None
    date = class_date(sch, cls)
    if as_image:
        await send_schedule_photo(bot, chat_id, cls, date, lessons, live_on=False,
                                  caption=f"{prefix}🖼 <b>Расписание {html.escape(cls)}</b>\n📅 {html.escape(short_date(date))}",
                                  parse_mode="HTML")
    else:
        await safe_call(bot.send_message, chat_id, prefix + format_text(cls, date, lessons), parse_mode="HTML")
    return class_hash(date, lessons)


CHAT_HELP = ("👋 <b>Бот расписания школы №34</b>\n\n"
             "Чтобы я присылал сюда расписание класса, администратор группы пишет:\n"
             "<code>/class 9д</code> — привязать чат к классу (свой вместо 9д)\n\n"
             "<b>Команды в чате:</b>\n"
             "/schedule — расписание текстом\n"
             "/image — расписание картинкой\n"
             "/bells — расписание звонков\n"
             "/class — на что настроен чат\n\n"
             "<b>Для админов группы:</b>\n"
             "<code>/class text</code> или <code>/class image</code> — в каком виде присылать обновления\n"
             "<code>/class off</code> — отвязать чат")


@chat_router.my_chat_member(F.chat.type.in_(GROUPS))
async def bot_membership(ev: ChatMemberUpdated, bot: Bot):
    """Бота добавили в группу — здороваемся; удалили — забываем привязку."""
    new, old = ev.new_chat_member.status, ev.old_chat_member.status
    if new in ("left", "kicked"):
        if unbind_chat(ev.chat.id):
            log.info("Бота убрали из чата %s — привязка к классу удалена", ev.chat.id)
    elif old in ("left", "kicked") and new in ("member", "administrator"):
        try:
            await safe_call(bot.send_message, ev.chat.id, CHAT_HELP, parse_mode="HTML")
        except Exception as e:
            log.info("Не удалось поздороваться в чате %s: %s", ev.chat.id, e)


@chat_router.message(Command("start", "help"), F.chat.type.in_(GROUPS))
async def chat_help(m: Message):
    await m.answer(CHAT_HELP, parse_mode="HTML")


@chat_router.message(Command("class"), F.chat.type.in_(GROUPS))
async def chat_class(m: Message, bot: Bot):
    parts = (m.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    rec = S.class_chats.get(m.chat.id)
    if not arg:
        if rec:
            return await m.answer(f"💬 Чат привязан к классу <b>{html.escape(rec['cls'])}</b>. Обновления приходят "
                                  f"<b>{'картинкой' if rec.get('img') else 'текстом'}</b>.\n\n"
                                  "Админы группы: <code>/class 9д</code> — сменить класс, <code>/class text</code> / "
                                  "<code>/class image</code> — вид, <code>/class off</code> — отвязать.", parse_mode="HTML")
        return await m.answer("Чат не привязан к классу. Администратор группы: <code>/class 9д</code>", parse_mode="HTML")
    if not await can_manage_chat(bot, m):
        return await m.answer("⛔ Привязывать чат к классу могут только администраторы группы.")
    low = arg.lower()
    if low in ("off", "выкл", "stop", "стоп"):
        return await m.answer("✅ Отвязал. Обновления сюда больше не приходят." if unbind_chat(m.chat.id)
                              else "Чат и так не привязан к классу.")
    if low in ("text", "текст", "image", "img", "картинка", "картинкой"):
        if not rec:
            return await m.answer("Сначала привяжи чат к классу: <code>/class 9д</code>", parse_mode="HTML")
        rec["img"] = 0 if low in ("text", "текст") else 1
        save_class_chats()
        return await m.answer(f"✅ Обновления будут приходить <b>{'картинкой' if rec['img'] else 'текстом'}</b>.",
                              parse_mode="HTML")
    cls = resolve_class(arg)
    if not cls:
        return await m.answer(f"🤷 Не нашёл класс «{html.escape(arg)}» в текущем расписании. "
                              "Напиши, например: <code>/class 9д</code>", parse_mode="HTML")
    if chat_owner(cls, exclude=m.chat.id) is not None:  # класс уже занят другой группой
        stay = S.class_chats.get(m.chat.id)
        text = (f"🔒 Класс <b>{html.escape(cls)}</b> уже привязан к другой группе, поэтому привязать его сюда нельзя.\n\n"
                "Чтобы отвязать его от той группы, напишите администратору бота"
                + (f": {html.escape(ADMIN_CONTACT)}" if ADMIN_CONTACT else "")
                + " — он отвяжет класс, после этого его можно будет привязать здесь.")
        if stay:
            text += f"\n\nЭтот чат пока остаётся привязанным к классу <b>{html.escape(stay['cls'])}</b>."
        if is_admin(m.from_user):
            text += "\n\n🛠 Ты админ бота: отвязать можно в панели — /chats."
        return await m.answer(text, parse_mode="HTML")
    bind_chat(m.chat.id, cls, m.chat.title)
    rec = S.class_chats[m.chat.id]
    await m.answer(f"✅ Чат привязан к классу <b>{html.escape(cls)}</b>. Когда расписание изменится, я напишу сюда. "
                   "Команды: /schedule, /image, /bells.", parse_mode="HTML")
    rec["seen"] = await send_class_schedule(bot, m.chat.id, rec, bool(rec["img"]))
    save_class_chats()


async def _chat_show(m: Message, bot: Bot, as_image: bool):
    rec = S.class_chats.get(m.chat.id)
    if not rec:
        return await m.answer("Чат не привязан к классу. Администратор группы: <code>/class 9д</code>", parse_mode="HTML")
    if not _chat_cooldown_ok(m.chat.id):
        return  # не засоряем чат, если командой пользуются слишком часто
    inc("chat_cmd")
    await send_class_schedule(bot, m.chat.id, rec, as_image)


@chat_router.message(Command("schedule"), F.chat.type.in_(GROUPS))
async def chat_schedule(m: Message, bot: Bot):
    await _chat_show(m, bot, False)


@chat_router.message(Command("image"), F.chat.type.in_(GROUPS))
async def chat_image(m: Message, bot: Bot):
    await _chat_show(m, bot, True)


@chat_router.message(Command("bells"), F.chat.type.in_(GROUPS))
async def chat_bells(m: Message):
    if _chat_cooldown_ok(m.chat.id):
        inc("chat_cmd")
        await m.answer(BELLS_TEXT, parse_mode="HTML")


# ---------- классный чат: уведомления об изменениях ----------
async def _notify_chat(bot: Bot, chat_id: int, date: str, lessons: list, h: str):
    rec = S.class_chats.get(chat_id)
    if rec is None or rec.get("seen") == h:
        return
    rec["seen"] = h  # даже при ошибке, чтобы не слать повторно каждую проверку
    save_class_chats()
    prefix = "🔔 <b>Расписание обновилось!</b>\n"
    for _ in range(2):  # второй заход — если группа стала супергруппой и сменила id
        try:
            if rec.get("img"):
                await send_schedule_photo(bot, chat_id, rec["cls"], date, lessons, live_on=False,
                                          caption=f"{prefix}📅 {html.escape(short_date(date))}", parse_mode="HTML")
            else:
                await safe_call(bot.send_message, chat_id, prefix + "\n" + format_text(rec["cls"], date, lessons),
                                parse_mode="HTML")
            inc("chat_notified")
            return
        except TelegramMigrateToChat as e:
            rebind_chat(chat_id, e.migrate_to_chat_id)
            chat_id = e.migrate_to_chat_id
        except TelegramForbiddenError:
            unbind_chat(chat_id)  # бота выгнали или запретили писать
            log.info("Чат %s закрыт для бота — привязка к классу удалена", chat_id)
            return
        except TelegramBadRequest as e:
            if "chat not found" in str(e).lower():
                unbind_chat(chat_id)
                log.info("Чат %s не найден — привязка к классу удалена", chat_id)
            else:
                log.warning("Не отправлено в чат %s: %s", chat_id, e)
            return
        except Exception as e:
            log.warning("Не отправлено в чат %s: %s", chat_id, e)
            return


async def notify_class_chats(bot: Bot):
    """Присылает обновление в классные чаты, где расписание класса изменилось."""
    if S.maintenance or not S.class_chats:
        return
    sch, todo, dirty = current(), [], False
    for chat_id, rec in list(S.class_chats.items()):
        lessons = sch["classes"].get(rec["cls"])
        if lessons is None:
            continue
        date = class_date(sch, rec["cls"])
        h = class_hash(date, lessons)
        if rec.get("seen") is None:  # новая привязка: молча запоминаем текущее состояние
            rec["seen"], dirty = h, True
        elif rec["seen"] != h:
            todo.append((chat_id, date, lessons, h))
    if dirty:
        save_class_chats()
    if todo:
        await fan_out(todo, lambda t: _notify_chat(bot, *t))


# ---------- inline-режим: @бот 9д в любом чате ----------
def inline_storage_chat() -> int:
    return int(INLINE_STORAGE_ENV) if INLINE_STORAGE_ENV else ADMIN_ID


async def inline_photo_id(bot: Bot, cls: str, date: str, lessons: list, dark: bool):
    """file_id картинки для inline. Если такой картинки в Telegram ещё нет — загружаем её в служебный чат
    (сообщение сразу удаляется). Без подсветки текущего урока: картинку отправят в чат надолго."""
    key = image_key(0, cls, date, lessons, live_on=False, dark=dark)
    fid = _photo_ids.get(key)
    if fid:
        return fid
    chat = inline_storage_chat()
    try:
        msg = await send_schedule_photo(bot, chat, cls, date, lessons, live_on=False, dark=dark,
                                        disable_notification=True)
    except Exception as e:
        log.warning("Не удалось подготовить картинку для inline: %s", e)
        return None
    try:
        await bot.delete_message(chat, msg.message_id)
    except Exception:
        pass
    return _photo_ids.get(key)


def _lessons_word(n: int) -> str:
    return "урок" if n % 10 == 1 and n % 100 != 11 else "урока" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "уроков"


def _article(rid: str, title: str, description: str, text: str) -> dict:
    return {"kind": "article", "id": rid, "title": title, "description": description, "text": text}


async def _inline_for_class(bot: Bot, cls: str, sch: dict, with_photos: bool) -> list:
    lessons, date = sch["classes"][cls], class_date(sch, cls)
    short, n = short_date(date), len(visible(lessons))
    info = f"{short} · {n} {_lessons_word(n)}" if n else f"{short} · уроков нет"
    out = []
    if with_photos:
        light, dark = await asyncio.gather(inline_photo_id(bot, cls, date, lessons, False),
                                           inline_photo_id(bot, cls, date, lessons, True))
        caption = f"🖼 <b>Расписание {html.escape(cls)}</b>\n📅 {html.escape(short)}"
        for rid, fid, title in (("pl", light, f"🖼 {cls} · светлая тема"), ("pd", dark, f"🌙 {cls} · тёмная тема")):
            if fid:
                out.append({"kind": "photo", "id": rid, "file_id": fid, "title": title, "description": info,
                            "caption": caption})
    out.append(_article("t", f"📝 {cls} · текстом", info, format_text(cls, date, lessons)))
    return out


async def inline_results(bot: Bot, uid: int, query: str, with_photos: bool = True) -> list:
    """Что показать на запрос @бот <query>: список словарей (kind photo/article) — переводятся в объекты aiogram отдельно."""
    q = (query or "").strip()
    if S.maintenance and uid != ADMIN_ID:
        return [_article("m", "🛠 Идут технические работы", "Попробуйте позже", "🛠 Бот на технических работах. Попробуйте позже.")]
    sch = current()
    classes = sch["classes"]
    if not classes:
        return [_article("e", "Расписание ещё не загружено", "Попробуйте через минуту", "Расписание ещё не загружено.")]
    cls = resolve_class(q) if q else S.users.get(uid)
    if cls and cls in classes:
        return await _inline_for_class(bot, cls, sch, with_photos)
    if q.isdigit():  # «9» — вся параллель
        group = sorted((c for c in classes if grade_of(c) == int(q)), key=class_sort_key)[:INLINE_MAX_CLASSES]
        if group:
            out = []
            for i, c in enumerate(group):
                date, n = class_date(sch, c), len(visible(classes[c]))
                out.append(_article(f"c{i}", f"📝 {c}", f"{short_date(date)} · {n} {_lessons_word(n)}",
                                    format_text(c, date, classes[c])))
            return out
    if not q:
        return [_article("h", "Напиши класс, например 9д", "Выбери класс в боте — и подсказка появится сразу",
                         "ℹ️ Чтобы увидеть расписание, напиши в строке бота класс, например 9д.")]
    return [_article("n", f"Класс «{q}» не найден", "Проверь написание, например: 9д", f"🤷 Класс «{q}» не найден в расписании.")]


def inline_objects(items: list) -> list:
    out = []
    for it in items:
        if it["kind"] == "photo":
            out.append(InlineQueryResultCachedPhoto(id=it["id"], photo_file_id=it["file_id"], title=it["title"],
                                                    description=it["description"], caption=it["caption"],
                                                    parse_mode="HTML"))
        else:
            out.append(InlineQueryResultArticle(
                id=it["id"], title=it["title"], description=it["description"],
                input_message_content=InputTextMessageContent(message_text=it["text"], parse_mode="HTML")))
    return out


@user_router.inline_query()
async def inline_handler(q: InlineQuery, bot: Bot):
    inc("inline")
    try:  # Telegram ждёт ответ недолго: если картинки готовятся дольше, отвечаем хотя бы текстом
        items = await asyncio.wait_for(inline_results(bot, q.from_user.id, q.query), 8)
    except asyncio.TimeoutError:
        items = await inline_results(bot, q.from_user.id, q.query, with_photos=False)
    personal = not (q.query or "").strip()  # без запроса показываем «мой» класс — ответ у каждого свой
    try:
        await safe_call(q.answer, inline_objects(items), cache_time=5 if personal else 20, is_personal=personal)
    except TelegramBadRequest as e:  # запрос успел устареть — это нормально
        log.debug("inline: %s", e)


# ==========================================================================
# Middleware, ошибки, запуск
# ==========================================================================

class Stats(BaseMiddleware):
    """Запоминает пользователей (первое/последнее обращение, имя, username). Админа не считает."""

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
    """На тех. работах всем, кроме админа, отвечает заглушкой."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if S.maintenance and not is_admin(user):
            chat = data.get("event_chat")
            if isinstance(event, Message) and chat is not None and chat.type != "private":
                return  # в группах на тех. работах молчим, иначе бот отвечал бы на каждое сообщение
            inc("blocked")
            if isinstance(event, CallbackQuery):
                await event.answer("🛠 Идут технические работы", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🛠 Идут технические работы. Попробуйте позже.")
            return
        return await handler(event, data)


STALE_CALLBACK = ("query is too old", "query id is invalid")   # на нажатие уже ответили или оно устарело


async def on_error(event: ErrorEvent):
    exc = event.exception
    if isinstance(exc, TelegramBadRequest) and any(t in str(exc).lower() for t in STALE_CALLBACK):
        # Действие уже выполнено, не удалось только «подтвердить» нажатие (обычно — когда одновременно запущено
        # два экземпляра бота). Пугать пользователя тут нечем.
        log.warning("Нажатие кнопки уже устарело или на него ответил другой экземпляр бота: %s", exc)
        return True
    log.error("Ошибка в обработчике: %s", exc, exc_info=exc)
    cb = event.update.callback_query
    if cb:  # чтобы у пользователя не крутились «часики» на кнопке
        try:
            await cb.answer("😕 Что-то пошло не так, попробуй ещё раз")
        except Exception:
            pass
    return True


async def health_server():
    """Мини-сервер для хостингов вроде Render/Koyeb, которым нужен открытый порт."""
    port = os.getenv("PORT")
    if not port:
        return
    app = web.Application()

    async def ok(_):
        return web.Response(text="ok")

    app.router.add_get("/", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()


async def setup_group_commands(bot: Bot):
    """Подсказки команд в меню группового чата."""
    try:
        from aiogram.types import BotCommand, BotCommandScopeAllGroupChats
        await bot.set_my_commands(
            [BotCommand(command="schedule", description="Расписание текстом"),
             BotCommand(command="image", description="Расписание картинкой"),
             BotCommand(command="bells", description="Расписание звонков"),
             BotCommand(command="class", description="Привязать чат к классу")],
            scope=BotCommandScopeAllGroupChats())
    except Exception as e:
        log.warning("Не удалось задать команды для групп: %s", e)


async def main():
    load_state()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(Stats())
        observer.outer_middleware(Maintenance())
    dp.errors.register(on_error)
    # порядок важен: админские команды и кнопки — раньше всего, «не понял» — в самом конце
    dp.include_routers(admin_router, chat_router, user_router, fallback_router)
    await bot.delete_webhook(drop_pending_updates=True)
    await setup_group_commands(bot)
    await health_server()
    await auto_restore(bot)
    await asyncio.to_thread(warm_up)
    tasks = [asyncio.create_task(poll_loop(bot)), asyncio.create_task(backup_loop(bot))]
    try:
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()
        if _http is not None and not _http.closed:
            await _http.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
