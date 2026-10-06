import asyncio
import html
import io
import json
import logging
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, InputMediaPhoto, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiohttp import web

from schedule import (class_hash, format_all, format_text, grade_of,
                      load_file_schedule, norm_class, parse_site, render_image, visible)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
ADMIN_USERNAME = os.environ["ADMIN_USERNAME"].lstrip("@").lower()
URL = os.getenv("SCHEDULE_URL",
                "https://school34-ku.ru/raspisanie-urokov-grafik-konsultatsij/godovoj-kalendarnyj-uchebnyj-grafik-2")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "300"))  # секунды (5 минут)
TEST_FILE = Path(__file__).with_name("test_schedule.json")

BTN_SCHEDULE, BTN_IMAGE, BTN_CHANGE, BTN_ADMIN = "📝 Расписание", "🖼 Картинкой", "🔄 Сменить класс", "⚙️ Админ-панель"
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

# Звонки по умолчанию (с фото в школе). Админ может заменить текстом или фото из админ-панели.
DEFAULT_BELLS = """🔔 Расписание звонков (пн–пт)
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


class S:  # всё хранится только в памяти
    site = {"date": "", "classes": {}}
    file = None            # расписание из файла/фото админа
    bells_text = None      # свой текст звонков (None = по умолчанию)
    bells_photos = []      # file_id фото со звонками
    awaiting = None        # что админ сейчас загружает: bells_text | bells_photo
    mode = "site"          # "site" | "file"
    maintenance = False    # тех. работы
    users = {}             # user_id -> класс
    seen = {}              # user_id -> хэш расписания, которое он уже получил
    known = {}             # user_id -> {"first": ts, "last": ts} (без админа)
    stats = Counter()      # text, image, notified, recognized, blocked
    started = time.time()
    last_check = None
    last_error = None


def current():
    return S.file if (S.mode == "file" and S.file) else S.site


def is_admin(user) -> bool:
    return bool(user) and user.id == ADMIN_ID and (user.username or "").lower() == ADMIN_USERNAME


# ---------- тех. работы ----------
class Stats(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = data.get("event_from_user")
        if u and not is_admin(u):
            now = time.time()
            S.known.setdefault(u.id, {"first": now})["last"] = now
        return await handler(event, data)


class Maintenance(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if S.maintenance and not is_admin(user):
            S.stats["blocked"] += 1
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
        S.last_error = None
    except Exception as e:
        S.last_error = f"{type(e).__name__}: {e}"
        log.warning("Ошибка проверки сайта: %s", S.last_error)
    S.last_check = time.strftime("%d.%m %H:%M:%S")


def mark_seen(uid):
    sch, cls = current(), S.users.get(uid)
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is not None:
        S.seen[uid] = class_hash(sch["date"], lessons)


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
            continue
        if S.seen[uid] == h:
            continue
        S.seen[uid] = h  # даже при ошибке, чтобы не слать повторно каждые 5 минут
        try:
            await bot.send_message(
                uid, "🔔 <b>Расписание обновилось!</b>\n\n" + format_text(cls, sch["date"], lessons),
                parse_mode="HTML")
            S.stats["notified"] += 1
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


# ---------- клавиатуры ----------
def main_kb(user):
    kb = ReplyKeyboardBuilder()
    kb.button(text=BTN_SCHEDULE)
    kb.button(text=BTN_IMAGE)
    kb.button(text=BTN_BELLS)
    kb.button(text=BTN_LEFT)
    kb.button(text=BTN_CHANGE)
    if is_admin(user):
        kb.button(text=BTN_ADMIN)
        kb.adjust(2, 2, 2)
    else:
        kb.adjust(2, 2, 1)
    return kb.as_markup(resize_keyboard=True)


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


async def ask_grade(m: Message):
    if not current()["classes"]:
        return await m.answer("Расписание ещё не загружено, попробуйте через минуту 🙏")
    await m.answer("Выбери параллель:", reply_markup=grades_kb())


# ---------- пользователь ----------
@router.message(CommandStart())
async def start(m: Message):
    await m.answer("👋 Привет! Я показываю расписание школы №34 и сообщаю, когда оно меняется. Наш канал https://t.me/school34b просим подписаться что бы знать все новости.",
                   reply_markup=main_kb(m.from_user))
    cls = S.users.get(m.from_user.id)
    if cls:
        await m.answer(f"Твой класс: <b>{html.escape(cls)}</b>", parse_mode="HTML")
    else:
        await ask_grade(m)


@router.callback_query(F.data.startswith("g:"))
async def pick_grade(cb: CallbackQuery):
    g = int(cb.data[2:])
    classes = sorted(c for c in current()["classes"] if grade_of(c) == g)
    kb = InlineKeyboardBuilder()
    for c in classes:
        kb.button(text=c, callback_data=f"c:{c}")
    kb.button(text="⬅️ Назад", callback_data="chg")
    kb.adjust(3)
    await safe_edit(cb, f"{g} классы — выбери свой:", kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("c:"))
async def pick_class(cb: CallbackQuery):
    cls = cb.data[2:]
    S.users[cb.from_user.id] = cls
    mark_seen(cb.from_user.id)
    await safe_edit(cb, f"✅ Класс: <b>{html.escape(cls)}</b>")
    await cb.message.answer("Кнопки внизу 👇", reply_markup=main_kb(cb.from_user))
    await cb.answer()


@router.callback_query(F.data == "chg")
async def change_cb(cb: CallbackQuery):
    await safe_edit(cb, "Выбери параллель:", grades_kb())
    await cb.answer()


@router.message(F.text == BTN_CHANGE)
async def change_btn(m: Message):
    await ask_grade(m)


async def send_schedule(m: Message, as_image: bool):
    cls, sch = S.users.get(m.from_user.id), current()
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is None:
        await m.answer("Сначала выбери класс 👇")
        return await ask_grade(m)
    mark_seen(m.from_user.id)
    S.stats["image" if as_image else "text"] += 1
    if as_image:
        png = render_image(cls, sch["date"], lessons)
        await m.answer_photo(BufferedInputFile(png, "schedule.png"))
    else:
        await m.answer(format_text(cls, sch["date"], lessons), parse_mode="HTML")


@router.message(F.text == BTN_SCHEDULE)
async def btn_text(m: Message):
    await send_schedule(m, False)


@router.message(F.text == BTN_IMAGE)
async def btn_img(m: Message):
    await send_schedule(m, True)


def _min(t: str) -> int:
    h, m = t.split(".")
    return int(h) * 60 + int(m)


def _fmt_left(mins: int) -> str:
    h, m = divmod(mins, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин"


def countdown_text(cls: str, lessons: list) -> str:
    now = now_local()
    if now.weekday() == 6:
        return "😴 Сегодня воскресенье — уроков нет!"
    bells = BELLS_SAT if now.weekday() == 5 else BELLS_WEEKDAY
    t = now.hour * 60 + now.minute
    subj = {l["n"]: l["subject"] for l in visible(lessons) if 1 <= l["n"] <= len(bells)}
    if not subj:
        return f"У класса {cls} в расписании нет уроков 🎉"
    name = lambda i: subj.get(i) if subj.get(i) not in (None, "", "---") else "окно"
    first_n, last_n = min(subj), max(subj)
    head = f"🕒 Сейчас {now:%H:%M}\n"
    if t < _min(bells[first_n - 1][0]):
        return (head + f"🌅 Уроки ещё не начались. Первый урок — {first_n}-й в {bells[first_n - 1][0]}: {name(first_n)}\n"
                f"⏳ Осталось: {_fmt_left(_min(bells[first_n - 1][0]) - t)}")
    if t >= _min(bells[last_n - 1][1]):
        return head + "🎉 Твои уроки на сегодня закончились. Свобода!"
    for i, (a, b) in enumerate(bells, 1):
        if _min(a) <= t < _min(b):
            nxt = f"\nДальше: {name(i + 1)}" if i < last_n else "\nЭто твой последний урок 🏁"
            return head + f"📚 Идёт {i}-й урок: {name(i)}\n⏳ До звонка: {_fmt_left(_min(b) - t)}{nxt}"
        if t < _min(a):
            return head + f"☕ Перемена. До {i}-го урока ({name(i)}): {_fmt_left(_min(a) - t)}"
    return head + "🎉 Уроки закончились."


@router.message(F.text == BTN_LEFT)
async def left_btn(m: Message):
    cls, sch = S.users.get(m.from_user.id), current()
    lessons = sch["classes"].get(cls) if cls else None
    if lessons is None:
        await m.answer("Сначала выбери класс 👇")
        return await ask_grade(m)
    S.stats["left"] += 1
    await m.answer(countdown_text(cls, lessons) + f"\n\n<i>По расписанию: {html.escape(sch['date'])}</i>",
                   parse_mode="HTML")


@router.message(F.text == BTN_BELLS)
async def bells(m: Message):
    S.stats["bells"] += 1
    custom = S.bells_text or S.bells_photos
    if S.bells_text or not S.bells_photos:
        await m.answer(S.bells_text or DEFAULT_BELLS)
    if S.bells_photos:
        if len(S.bells_photos) == 1:
            await m.answer_photo(S.bells_photos[0])
        else:
            await m.answer_media_group([InputMediaPhoto(media=f) for f in S.bells_photos[:10]])


# ---------- админ-панель ----------
def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🛠 Тех. работы: {'ВКЛ ✅' if S.maintenance else 'выкл'}", callback_data="a:maint")
    kb.button(text="📊 Статистика", callback_data="a:stats")
    kb.button(text="📣 Рассылка", callback_data="a:say")
    kb.button(text="📚 Вся школа текстом", callback_data="a:all")
    kb.button(text="📄 Загрузить файл (.json)", callback_data="a:upload")
    kb.button(text="🔔 Звонки: текст", callback_data="a:bt")
    kb.button(text="🔔 Звонки: фото", callback_data="a:bp")
    kb.button(text="♻️ Звонки по умолчанию", callback_data="a:bd")
    kb.button(text="🧪 Тестовое расписание", callback_data="a:test")
    kb.button(text="📥 Скачать шаблон", callback_data="a:tpl")
    kb.button(text=f"🔀 Режим: {'ФАЙЛ' if S.mode == 'file' else 'САЙТ'}", callback_data="a:mode")
    kb.button(text="🔄 Проверить сайт сейчас", callback_data="a:check")
    kb.button(text="🗑 Удалить файл", callback_data="a:del")
    kb.adjust(1, 2, 1, 1, 2, 1, 2, 1, 1, 1)
    return kb.as_markup()


def stats_text():
    now = time.time()
    day = now - 86400
    total = len(S.known)
    users = [c for uid, c in S.users.items() if uid != ADMIN_ID]
    active = sum(1 for k in S.known.values() if k["last"] > day)
    new = sum(1 for k in S.known.values() if k["first"] > day)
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
            f"📣 Рассылок: {S.stats['broadcast']}\n"
            f"🛠 Отказов на тех. работах: {S.stats['blocked']}\n"
            f"⏱ Бот работает: {up // 3600} ч {up % 3600 // 60} мин\n"
            f"<i>Статистика хранится в памяти и обнуляется при перезапуске.</i>")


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
    elif target.isdigit():
        ids = [u for u, c in S.users.items() if grade_of(c) == int(target)]
    else:
        cls = norm_class(target)
        ids = [u for u, c in S.users.items() if c == cls]
    ids = [u for u in ids if u != ADMIN_ID]
    if not ids:
        return await m.answer("Некому отправлять: такого класса/получателей нет.")
    ok = 0
    for uid in ids:
        try:
            await bot.send_message(uid, "📣 <b>Сообщение от администрации</b>\n\n" + html.escape(text), parse_mode="HTML")
            ok += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            log.warning("Рассылка: не доставлено %s: %s", uid, e)
    S.stats["broadcast"] += 1
    await m.answer(f"✅ Доставлено: {ok} из {len(ids)}")


SAY_HELP = ("📣 <b>Рассылка</b>\n"
            "<code>/say all Текст</code> — всем\n"
            "<code>/say 5 Текст</code> — всем пятиклассникам\n"
            "<code>/say 5а Текст</code> — одному классу")


def status_text():
    err = html.escape(S.last_error) if S.last_error else "нет"
    return (f"⚙️ <b>Админ-панель</b>\n"
            f"Тех. работы: <b>{'ВКЛ' if S.maintenance else 'выкл'}</b>\n"
            f"Режим: <b>{S.mode}</b> | файл: {'есть' if S.file else 'нет'}\n"
            f"Дата: {html.escape(current()['date'] or '—')}\n"
            f"Классов: {len(current()['classes'])}\n"
            f"Пользователей: {len(S.known)}\n"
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
    if act == "maint":
        S.maintenance = not S.maintenance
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
    elif act == "bt":
        S.awaiting = "bells_text"
        await cb.message.answer("Пришли следующим сообщением текст расписания звонков. /cancel — отмена.")
    elif act == "bp":
        S.awaiting, S.bells_photos = "bells_photo", []
        await cb.message.answer("Пришли фото расписания звонков (можно несколько по одному). "
                                "Когда закончишь — нажми «Готово».", reply_markup=done_kb())
    elif act == "bdone":
        S.awaiting = None
        await cb.message.answer(f"✅ Сохранено фото: {len(S.bells_photos)}.")
    elif act == "bd":
        S.bells_text, S.bells_photos, S.awaiting = None, [], None
    elif act == "tpl":
        await cb.message.answer_document(BufferedInputFile(TEST_FILE.read_bytes(), "schedule_template.json"))
    elif act == "test":
        S.file, S.mode = load_file_schedule(TEST_FILE.read_bytes()), "file"
        await notify_changes(bot)
    elif act == "mode":
        if S.mode == "site" and not S.file:
            return await cb.answer("Сначала загрузи файл", show_alert=True)
        S.mode = "file" if S.mode == "site" else "site"
        await notify_changes(bot)
    elif act == "check":
        await fetch_site()
        await notify_changes(bot)
    elif act == "del":
        S.file, S.mode = None, "site"
        await notify_changes(bot)
    await safe_edit(cb, status_text(), admin_kb())
    await cb.answer("Готово")


# ---------- файлы и звонки от админа ----------
def done_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Готово", callback_data="a:bdone")
    return kb.as_markup()


@router.message(F.photo)
async def got_photo(m: Message):
    if is_admin(m.from_user) and S.awaiting == "bells_photo":
        S.bells_photos.append(m.photo[-1].file_id)
        await m.answer(f"Фото добавлено ({len(S.bells_photos)}). Пришли ещё или нажми «Готово».", reply_markup=done_kb())


@router.message(F.document)
async def got_file(m: Message, bot: Bot):
    if not is_admin(m.from_user):
        return
    if m.document.file_size > 1_000_000:
        return await m.answer("Файл слишком большой.")
    buf = io.BytesIO()
    await bot.download(m.document, destination=buf)
    try:
        S.file = load_file_schedule(buf.getvalue())
    except Exception as e:
        return await m.answer(f"❌ Не смог разобрать файл: {e}")
    S.mode = "file"
    await notify_changes(bot)
    await m.answer(f"✅ Файл загружен: классов — {len(S.file['classes'])}. Режим: файл.\n/admin")


@router.message(Command("cancel"))
async def cancel_cmd(m: Message):
    if is_admin(m.from_user):
        S.awaiting = None
        await m.answer("Отменено.")


@router.message(F.text)
async def free_text(m: Message):
    """Админ присылает текст звонков после кнопки «Звонки: текст». Остальным не отвечаем."""
    if is_admin(m.from_user) and S.awaiting == "bells_text" and not m.text.startswith("/"):
        S.bells_text, S.awaiting = m.text, None
        await m.answer("✅ Расписание звонков обновлено.")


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
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()


async def main():
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await health_server()
    task = asyncio.create_task(poll_loop(bot))  # noqa: F841
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
