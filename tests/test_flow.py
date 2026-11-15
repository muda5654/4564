import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ["ADMIN_ID"] = "1"
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "flow.db")

import aiogram_stubs  # noqa: E402
aiogram_stubs.install()

import db  # noqa: E402
import bot  # noqa: E402
from bot import S  # noqa: E402

# раньше это были отдельные модули; теперь всё живёт в bot.py
state = handlers_admin = handlers_user = sitewatch = ui = bot
from test_schedule import two_schedules  # noqa: E402

ADMIN, PUPIL = 1, 555


def buttons_of(markup):
    """[(текст, callback_data)] — и для настоящих клавиатур aiogram, и для заглушек."""
    if isinstance(markup, dict):
        return markup["buttons"]
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def sizes_of(markup):
    """Сколько кнопок в каждом ряду — и для настоящих клавиатур aiogram, и для заглушек."""
    if isinstance(markup, dict):
        return tuple(markup["sizes"])
    rows = getattr(markup, "inline_keyboard", None) or getattr(markup, "keyboard")
    return tuple(len(r) for r in rows)


def count_of(markup):
    if isinstance(markup, dict):
        return len(markup["buttons"])
    stub_buttons = getattr(markup, "buttons", None)  # заглушки aiogram хранят кнопки плоским списком
    if stub_buttons is not None:
        return len(stub_buttons)
    return sum(sizes_of(markup))


class FakeBot:
    def __init__(self):
        self.sent, self.deleted, self.photos, self.events, self._id = [], [], [], [], 100

    async def send_message(self, chat_id, text, **kw):
        self._id += 1
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, kb=kw.get("reply_markup"), message_id=self._id))
        self.events.append(("send", chat_id, self._id))
        return SimpleNamespace(message_id=self._id)

    async def send_photo(self, chat_id, photo, **kw):
        await asyncio.sleep(0.01)   # «сеть»: за это время параллельные запросы успевают начаться
        self._id += 1
        self.photos.append(SimpleNamespace(chat_id=chat_id, photo=photo, kw=kw, message_id=self._id))
        self.events.append(("photo", chat_id, self._id))
        return SimpleNamespace(message_id=self._id, photo=[SimpleNamespace(file_id=f"fid{self._id}")])

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        self.events.append(("delete", chat_id, message_id))

    def to(self, chat_id):
        return [m for m in self.sent if m.chat_id == chat_id]


class _AiogramMethod:
    """Как настоящий cb.answer() в aiogram: можно await-ить, но это не корутина и не хешируется
    (из-за этого asyncio.gather в Python 3.14 падал с TypeError)."""
    __hash__ = None

    def __init__(self, coro):
        self._coro = coro

    def __await__(self):
        return self._coro.__await__()


class FakeCallback:
    def __init__(self, data, uid=ADMIN):
        self.data, self.from_user = data, SimpleNamespace(id=uid)
        self.answers, self.edits = [], []
        self.message = SimpleNamespace(edit_text=self._edit, answer=self._noop)

    async def _edit(self, text, **kw):
        self.edits.append(text)

    async def _noop(self, *a, **k):
        pass

    def answer(self, text=None, **kw):
        async def _do():
            self.answers.append(text)
        return _AiogramMethod(_do())


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class AdminFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init()

    def setUp(self):
        for k in ("site", "site_all", "site_choice", "site_prompt", "archive"):
            db.kv_set(k, None)
        S.site, S.site_all, S.site_choice, S.site_prompt = {"date": "", "classes": {}}, [], None, None
        S.archive, S.mode, S.file, S.maintenance = {}, "site", None, False
        S.users, S.seen, S.prefs = {PUPIL: "9а", 556: "5а"}, {}, {}
        self.bot = FakeBot()

    def pick_button(self, label_part):
        prompt = self.bot.to(ADMIN)[-1]
        return next(cd for t, cd in buttons_of(prompt.kb) if label_part in t)

    def test_admin_gets_question_and_pick_16_publishes_16(self):
        # ученики уже видят старое расписание на 12-е
        S.site = {"date": "Расписание уроков на 12 ноября",
                  "classes": {"9а": [{"n": 1, "subject": "Старое", "time": ""}]}}
        S.seen[PUPIL] = sitewatch.class_hash("Расписание уроков на 12 ноября", S.site["classes"]["9а"])

        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))

        msgs = self.bot.to(ADMIN)
        self.assertEqual(len(msgs), 1, "админу должно прийти ровно одно сообщение")
        self.assertIn("На сайте несколько расписаний", msgs[0].text)
        labels = [t for t, _ in buttons_of(msgs[0].kb)]
        self.assertTrue(any("14 ноября" in t for t in labels))
        self.assertTrue(any("16 ноября" in t for t in labels))
        self.assertTrue(any("Оставить" in t for t in labels))

        run(sitewatch.sync_site(self.bot))  # следующая проверка сайта через 5 минут — не спамим
        self.assertEqual(len(self.bot.to(ADMIN)), 1)
        self.assertEqual(S.site["classes"]["9а"][0]["subject"], "Старое")  # до выбора 9а видит прежнее

        cb = FakeCallback(self.pick_button("16 ноября"))
        run(handlers_admin.pick_schedule(cb, self.bot))
        self.assertIn("16 ноября", cb.edits[-1])
        self.assertEqual(S.site["classes"]["9а"][0]["subject"], "Литература 312")
        pupil_msgs = self.bot.to(PUPIL)
        self.assertEqual(len(pupil_msgs), 1)
        self.assertIn("Литература 312", pupil_msgs[0].text)
        self.assertIn("16 ноября", pupil_msgs[0].text)
        self.assertNotIn("Физика 306", pupil_msgs[0].text)  # расписание 14-го сюда не попало

    def test_pick_14_publishes_14(self):
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        cb = FakeCallback(self.pick_button("14 ноября"))
        run(handlers_admin.pick_schedule(cb, self.bot))
        self.assertEqual(S.site["classes"]["9а"][0]["subject"], "Физика 306")
        self.assertEqual(S.site["classes"]["11а"][0]["subject"], "МХК 101")

    def test_stranger_cannot_pick(self):
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        cb = FakeCallback(self.pick_button("16 ноября"), uid=PUPIL)
        run(handlers_admin.pick_schedule(cb, self.bot))
        self.assertTrue(state.S.site_pending)
        self.assertNotIn("9а", S.site["classes"])

    def test_stale_button_asks_again(self):
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        cb = FakeCallback("sp:deadbeef")
        run(handlers_admin.pick_schedule(cb, self.bot))
        self.assertEqual(len(self.bot.to(ADMIN)), 2)  # прислал свежий вопрос
        self.assertTrue(state.S.site_pending)

    def test_prompt_removed_when_conflict_disappears(self):
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        first = self.bot.to(ADMIN)[0].message_id
        state.set_site_schedules(two_schedules()[:1])  # 16-е убрали с сайта
        run(sitewatch.sync_site(self.bot))
        self.assertIn((ADMIN, first), self.bot.deleted)
        self.assertIsNone(S.site_prompt)

    def test_no_question_when_single_schedule(self):
        state.set_site_schedules(two_schedules()[:1])
        run(sitewatch.sync_site(self.bot))
        self.assertEqual(self.bot.to(ADMIN), [])

    def test_no_question_in_file_mode(self):
        S.mode, S.file = "file", {"date": "x", "classes": {"9а": []}}
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        self.assertEqual(self.bot.to(ADMIN), [])

    def test_reminder_after_interval(self):
        state.set_site_schedules(two_schedules())
        run(sitewatch.sync_site(self.bot))
        S.site_prompt["ts"] -= sitewatch.PICK_REMIND_SEC + 1
        run(sitewatch.sync_site(self.bot))
        self.assertEqual(len(self.bot.to(ADMIN)), 2)
        self.assertEqual(len(self.bot.deleted), 1)  # старое напоминание убрано

    def test_keyboard_rows_match_button_count(self):
        S.site = {"date": "d", "classes": {c: [] for c in ("9а", "9б", "9в", "9г", "9д", "9е", "9ж",
                                                            "11а гуманитарный профиль", "11б", "10а")}}
        for kb in (ui.classes_kb(9), ui.classes_kb(11), ui.grades_kb(), ui.settings_kb(PUPIL)):
            self.assertEqual(sum(sizes_of(kb)), count_of(kb), kb)
        self.assertEqual(sizes_of(ui.classes_kb(9)), (4, 3, 1))  # 7 коротких: 4 + 3, затем «назад»
        for conflicted in (False, True):
            if conflicted:
                state.set_site_schedules(two_schedules())
            kb = handlers_admin.admin_kb()
            self.assertEqual(sum(sizes_of(kb)), count_of(kb), kb)

    def test_panels_render(self):
        state.set_site_schedules(two_schedules())
        self.assertIn("Жду твой выбор", handlers_admin.status_text())
        self.assertIn("a:pickdate", [cd for _, cd in buttons_of(handlers_admin.admin_kb())])
        state.choose_schedule("2026-11-16")
        self.assertIn("Выбрано", handlers_admin.status_text())
        handlers_admin.stats_text()
        ui.grades_kb(); ui.classes_kb(9); ui.settings_kb(PUPIL); ui.settings_text(PUPIL)
        self.assertEqual(count_of(ui.main_kb(SimpleNamespace(id=1))), 6)
        self.assertEqual(count_of(ui.main_kb(SimpleNamespace(id=2))), 5)


class ThemeTests(unittest.TestCase):
    LESSONS = [{"n": i, "subject": sub, "time": ""} for i, sub in
               enumerate(["Алгебра", "Литература", "Физика", "Русский язык"], 1)]
    DATE = "Расписание уроков на 16 ноября"

    @classmethod
    def setUpClass(cls):
        db.init()

    def setUp(self):
        S.prefs, S.users = {}, {PUPIL: "9а"}
        self._now = bot.now_local

    def tearDown(self):
        bot.now_local = self._now

    def at(self, y, mo, d, h, mi):
        from datetime import datetime
        bot.now_local = lambda: datetime(y, mo, d, h, mi, tzinfo=bot.TZ)

    def test_default_is_light_and_settings_show_theme_buttons(self):
        self.assertEqual(bot.pref(PUPIL, "theme"), 0)
        self.assertIn("светлая", bot.settings_text(PUPIL))
        datas = [cd for _, cd in buttons_of(bot.settings_kb(PUPIL))]
        self.assertIn("s:theme_light", datas)
        self.assertIn("s:theme_dark", datas)

    def test_choose_theme_persists_in_db(self):
        for act, expected, word in (("theme_dark", 1, "тёмная"), ("theme_light", 0, "светлая")):
            cb = FakeCallback("s:" + act, uid=PUPIL)
            cb.message.message_id = 7
            run(handlers_user.settings_cb(cb))
            self.assertEqual(bot.pref(PUPIL, "theme"), expected)
            self.assertIn(word, cb.edits[-1])
            S.prefs = {}
            S.users, S.seen, S.known, S.prefs = db.load_users()   # как после перезапуска
            self.assertEqual(bot.pref(PUPIL, "theme"), expected)

    def test_render_for_uses_theme(self):
        self.at(2026, 11, 17, 12, 0)   # другой день — подсветки нет, различается только тема
        light = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        bot.set_pref(PUPIL, "theme", True)
        dark = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.assertNotEqual(light, dark)

    def test_highlight_only_for_todays_schedule(self):
        self.at(2026, 11, 16, 10, 40)   # понедельник, идёт 3-й урок (10:25–11:10)
        today = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.at(2026, 11, 17, 10, 40)   # то же время, но расписание было на вчера
        other_day = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.assertNotEqual(today, other_day)

    def test_no_highlight_after_lessons(self):
        self.at(2026, 11, 16, 18, 0)
        evening = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.at(2026, 11, 17, 18, 0)
        other_day = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.assertEqual(evening, other_day)

    def test_saturday_uses_saturday_bells(self):
        sat = "Расписание уроков на 14 ноября"   # суббота: 2-й урок 9.20–10.05
        self.at(2026, 11, 14, 10, 0)
        saturday = bot.render_for(PUPIL, "9а", sat, self.LESSONS)
        # в будни в 10:00 тоже идёт 2-й урок (9.25–10.10), но подписи о минутах разные — картинки не совпадают
        self.at(2026, 11, 16, 10, 0)
        weekday = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.assertNotEqual(saturday, weekday)


class SpeedTests(unittest.TestCase):
    """Кэш картинок, отправка по file_id, параллельная рассылка."""
    LESSONS = [{"n": i, "subject": sub, "time": ""} for i, sub in enumerate(["Алгебра", "Литература", "Физика"], 1)]
    DATE = "Расписание уроков на 16 ноября"

    @classmethod
    def setUpClass(cls):
        db.init()

    def setUp(self):
        bot._img_cache.clear()
        bot._photo_ids.clear()
        bot._photo_pending.clear()
        S.prefs, S.users, S.seen = {}, {}, {}
        S.mode, S.file, S.maintenance = "site", None, False
        self._saved = (bot.now_local, bot.BROADCAST_RATE, bot.render_image)
        from datetime import datetime
        bot.now_local = lambda: datetime(2026, 11, 17, 12, 0, tzinfo=bot.TZ)   # другой день — без подсветки урока
        bot.BROADCAST_RATE = 10_000   # в тестах не ждём лимит Telegram

    def tearDown(self):
        bot.now_local, bot.BROADCAST_RATE, bot.render_image = self._saved

    def count_renders(self):
        calls = []
        real = bot.render_image

        def counting(*a, **k):
            calls.append(1)
            return real(*a, **k)
        bot.render_image = counting
        return calls

    def test_render_for_is_cached(self):
        calls = self.count_renders()
        a = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        b = bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)
        self.assertIs(a, b)
        self.assertEqual(len(calls), 1)
        bot.render_for(PUPIL, "9б", self.DATE, self.LESSONS)                      # другой класс — другая картинка
        bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS[:2])                  # другие уроки — другая картинка
        S.prefs = {PUPIL: {"theme": 1}}
        bot.render_for(PUPIL, "9а", self.DATE, self.LESSONS)                      # другая тема — другая картинка
        self.assertEqual(len(calls), 4)

    def test_cache_is_bounded(self):
        old = bot.IMG_CACHE_MAX
        bot.IMG_CACHE_MAX = 3
        try:
            for i in range(6):
                bot.render_for(PUPIL, f"9{'абвгде'[i]}", self.DATE, self.LESSONS)
            self.assertEqual(len(bot._img_cache), 3)
        finally:
            bot.IMG_CACHE_MAX = old

    def test_second_photo_goes_by_file_id(self):
        fake, calls = FakeBot(), self.count_renders()
        for uid in (1001, 1002):
            run(bot.send_schedule_photo(fake, uid, "9а", self.DATE, self.LESSONS, caption="x"))
        self.assertIsInstance(fake.photos[0].photo, bot.BufferedInputFile)
        self.assertIsInstance(fake.photos[1].photo, str)       # file_id: ни рисования, ни загрузки файла
        self.assertEqual(len(calls), 1)

    def test_simultaneous_requests_upload_once(self):
        fake, calls = FakeBot(), self.count_renders()

        async def go():
            await asyncio.gather(*(bot.send_schedule_photo(fake, 2000 + i, "9а", self.DATE, self.LESSONS)
                                   for i in range(10)))
        run(go())
        uploads = [p for p in fake.photos if isinstance(p.photo, bot.BufferedInputFile)]
        self.assertEqual(len(fake.photos), 10)
        self.assertEqual(len(uploads), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual({p.chat_id for p in fake.photos}, {2000 + i for i in range(10)})

    def test_bad_file_id_falls_back_to_upload(self):
        fake = FakeBot()
        run(bot.send_schedule_photo(fake, 1001, "9а", self.DATE, self.LESSONS))
        real_send = fake.send_photo

        async def picky(chat_id, photo, **kw):
            if isinstance(photo, str):
                raise bot.TelegramBadRequest(method=None, message="Bad Request: wrong file identifier specified")
            return await real_send(chat_id, photo, **kw)
        fake.send_photo = picky
        run(bot.send_schedule_photo(fake, 1002, "9а", self.DATE, self.LESSONS))
        self.assertEqual(len(fake.photos), 2)
        self.assertIsInstance(fake.photos[1].photo, bot.BufferedInputFile)   # file_id не подошёл — загрузили файл

    def notify_setup(self, n):
        S.site = {"date": self.DATE, "classes": {"9а": self.LESSONS}}
        S.users = {3000 + i: "9а" for i in range(n)}
        S.seen = {u: "old" for u in S.users}

    def test_notify_reaches_everyone_exactly_once(self):
        fake = FakeBot()
        self.notify_setup(40)
        run(bot.notify_changes(fake))
        self.assertEqual(sorted(m.chat_id for m in fake.sent), sorted(S.users))
        run(bot.notify_changes(fake))                    # повторная проверка ничего не шлёт
        self.assertEqual(len(fake.sent), 40)

    def test_notify_images_render_and_upload_once_per_class(self):
        fake, calls = FakeBot(), self.count_renders()
        self.notify_setup(25)
        S.prefs = {u: {"notify_img": 1} for u in S.users}
        run(bot.notify_changes(fake))
        self.assertEqual(len(fake.photos), 25)
        self.assertEqual(len([p for p in fake.photos if isinstance(p.photo, bot.BufferedInputFile)]), 1)
        self.assertEqual(len(calls), 1)

    def test_notify_skips_muted_but_marks_seen(self):
        fake = FakeBot()
        self.notify_setup(3)
        S.prefs = {3000: {"notify": 0}}
        run(bot.notify_changes(fake))
        self.assertEqual(sorted(m.chat_id for m in fake.sent), [3001, 3002])
        self.assertNotEqual(S.seen[3000], "old")

    def test_fan_out_keeps_order_and_survives_errors(self):
        async def worker(i):
            if i == 2:
                raise RuntimeError("boom")
            return i * 10
        self.assertEqual(run(bot.fan_out(range(5), worker)), [0, 10, None, 30, 40])

    def test_new_screen_is_sent_before_old_ones_are_deleted(self):
        fake = FakeBot()
        S.ui_messages = {777: {11, 12}}
        msg = run(bot.send_ui(fake, 777, "новый экран"))
        kinds = [e[0] for e in fake.events]
        self.assertEqual(kinds[0], "send")
        self.assertEqual(sorted(e[2] for e in fake.events if e[0] == "delete"), [11, 12])
        self.assertEqual(S.ui_messages[777], {msg.message_id})


# ==========================================================================
# Защита от сломанного сайта, классные чаты, inline-режим
# ==========================================================================
import time as _time  # noqa: E402
from datetime import datetime as _dt  # noqa: E402


def sched(n_classes, per=6, key="2026-11-16", date="Расписание уроков на 16 ноября"):
    classes = {f"{5 + i // 4}{'абвг'[i % 4]}": [{"n": k, "subject": f"Предмет{k}", "time": ""} for k in range(1, per + 1)]
               for i in range(n_classes)}
    return {"key": key, "date": date, "classes": classes}


class ChatBot(FakeBot):
    """FakeBot + права участников и «ломающиеся» чаты."""
    def __init__(self):
        super().__init__()
        self.members, self.fail = {}, {}

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.members.get((chat_id, user_id), "member"))

    def _maybe_fail(self, chat_id):
        if chat_id in self.fail:
            raise self.fail[chat_id]

    async def send_message(self, chat_id, text, **kw):
        self._maybe_fail(chat_id)
        return await super().send_message(chat_id, text, **kw)

    async def send_photo(self, chat_id, photo, **kw):
        self._maybe_fail(chat_id)
        return await super().send_photo(chat_id, photo, **kw)


def reset_world():
    for k in ("site", "site_all", "site_choice", "site_prompt", "archive", "class_chats"):
        db.kv_set(k, None)
    S.site, S.site_all, S.site_choice, S.site_prompt = {"date": "", "classes": {}}, [], None, None
    S.archive, S.mode, S.file, S.maintenance = {}, "site", None, False
    S.users, S.seen, S.prefs = {}, {}, {}
    S.class_chats, S.chat_last, S.suspect, S.alerts, S.fail_since = {}, {}, None, {}, None
    S.page_sig, S.last_error = None, None
    bot._img_cache.clear()
    bot._photo_ids.clear()
    bot._photo_pending.clear()


class _World(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init()

    def setUp(self):
        reset_world()
        self._saved = (bot.now_local, bot.BROADCAST_RATE)
        bot.now_local = lambda: _dt(2026, 11, 17, 12, 0, tzinfo=bot.TZ)  # другой день — без подсветки урока
        bot.BROADCAST_RATE = 10_000
        self.bot = ChatBot()

    def tearDown(self):
        bot.now_local, bot.BROADCAST_RATE = self._saved


class SiteSanityTests(_World):
    def publish(self, n=20):
        state.set_site_schedules([sched(n)])

    def test_metrics(self):
        self.assertEqual(bot.site_metrics([sched(4, per=3)]), (4, 12))

    def test_healthy_data_is_published(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(19)], "s1"))
        self.assertEqual(len(S.site["classes"]), 19)
        self.assertIsNone(S.suspect)
        self.assertEqual(self.bot.to(ADMIN), [])

    def test_big_drop_is_held_back_and_admin_asked_once(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))
        self.assertEqual(len(S.site["classes"]), 20, "ученики должны видеть прежнее")
        self.assertEqual(S.suspect["reason"], "классов 5 вместо 20")
        msgs = self.bot.to(ADMIN)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Подозрительное", msgs[0].text)
        self.assertEqual({cd for _, cd in buttons_of(msgs[0].kb)}, {"sus:ok", "sus:no"})
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))   # та же страница — не спамим
        self.assertEqual(len(self.bot.to(ADMIN)), 1)

    def test_lessons_drop_is_suspicious_even_if_classes_stay(self):
        self.publish(20)   # 20 классов × 6 уроков = 120
        run(bot.handle_site_data(self.bot, [sched(20, per=1)], "s1"))   # классы на месте, уроки пропали
        self.assertIn("уроков 20 вместо 120", S.suspect["reason"])
        self.assertEqual(len(S.site["classes"]["5а"]), 6)

    def test_small_school_is_never_suspicious(self):
        self.publish(5)    # меньше SANITY_MIN_CLASSES — сравнивать не с чем
        run(bot.handle_site_data(self.bot, [sched(1)], "s1"))
        self.assertEqual(len(S.site["classes"]), 1)

    def test_admin_accepts(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))
        cb = FakeCallback("sus:ok")
        run(handlers_admin.suspect_cb(cb, self.bot))
        self.assertEqual(len(S.site["classes"]), 5)
        self.assertIsNone(S.suspect)
        self.assertIn("Принял", cb.edits[-1])

    def test_admin_ignores(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))
        cb = FakeCallback("sus:no")
        run(handlers_admin.suspect_cb(cb, self.bot))
        self.assertEqual(len(S.site["classes"]), 20)
        self.assertIsNone(S.suspect)

    def test_stranger_cannot_decide(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))
        cb = FakeCallback("sus:ok", uid=PUPIL)
        run(handlers_admin.suspect_cb(cb, self.bot))
        self.assertIsNotNone(S.suspect)
        self.assertEqual(len(S.site["classes"]), 20)

    def test_stale_button(self):
        cb = FakeCallback("sus:ok")
        run(handlers_admin.suspect_cb(cb, self.bot))
        self.assertIn("неактуально", cb.edits[-1])

    def test_healthy_data_clears_suspect(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [sched(5)], "s1"))
        run(bot.handle_site_data(self.bot, [sched(20)], "s2"))
        self.assertIsNone(S.suspect)

    def test_empty_is_never_published_and_reported_once(self):
        self.publish(20)
        run(bot.handle_site_data(self.bot, [], "s1"))
        run(bot.handle_site_data(self.bot, [], "s2"))
        self.assertEqual(len(S.site["classes"]), 20)
        self.assertEqual(len(self.bot.to(ADMIN)), 1)
        self.assertIn("пустое", self.bot.to(ADMIN)[0].text)
        run(bot.handle_site_data(self.bot, [sched(20)], "s3"))        # сайт «вылечился»
        run(bot.handle_site_data(self.bot, [], "s4"))                 # снова сломался — сообщаем сразу
        self.assertEqual(len(self.bot.to(ADMIN)), 2)

    def test_admin_panel_shows_decision_buttons(self):
        self.assertNotIn("sus:ok", [cd for _, cd in buttons_of(bot.admin_kb())])
        S.suspect = {"schedules": [], "reason": "классов 5 вместо 20", "sig": "x"}
        self.assertIn("sus:ok", [cd for _, cd in buttons_of(bot.admin_kb())])
        self.assertEqual(sum(sizes_of(bot.admin_kb())), count_of(bot.admin_kb()))
        self.assertIn("Подозрительные", bot.status_text())

    # ---- fetch_site целиком ----
    def fake_site(self, page_exc=None, parse=None):
        class Resp:
            async def __aenter__(s):
                if page_exc:
                    raise page_exc
                return s

            async def __aexit__(s, *a):
                return False

            def raise_for_status(s):
                pass

            async def text(s, errors=None):
                return "<html>страница</html>"

        class Session:
            def get(s, url):
                return Resp()
        saved = (bot.http_session, bot.parse_site)
        bot.http_session = lambda: Session()
        bot.parse_site = parse or (lambda page, today: [sched(20)])
        self.addCleanup(lambda: (setattr(bot, "http_session", saved[0]), setattr(bot, "parse_site", saved[1])))

    def test_fetch_site_empty_page_alerts_immediately(self):
        def no_classes(page, today):
            raise ValueError("На странице не найдено ни одного класса")
        self.publish(20)
        self.fake_site(parse=no_classes)
        run(bot.fetch_site(self.bot))
        self.assertEqual(len(S.site["classes"]), 20)
        self.assertIn("пустое", self.bot.to(ADMIN)[0].text)
        self.assertIsNone(S.last_error)   # страница открылась — это не сетевая ошибка
        self.assertIsNotNone(S.page_sig)

    def test_fetch_site_publishes_normal_page(self):
        self.fake_site()
        run(bot.fetch_site(self.bot))
        self.assertEqual(len(S.site["classes"]), 20)
        self.assertEqual(self.bot.to(ADMIN), [])

    def test_site_down_alert_after_30_minutes_and_recovery(self):
        self.fake_site(page_exc=ConnectionError("нет связи"))
        run(bot.fetch_site(self.bot))
        self.assertEqual(self.bot.to(ADMIN), [], "короткий сбой — не тревожим")
        S.fail_since = _time.time() - bot.SITE_DOWN_ALERT_SEC - 5
        run(bot.fetch_site(self.bot))
        run(bot.fetch_site(self.bot))   # повторно в тот же час — без второго сообщения
        self.assertEqual(len(self.bot.to(ADMIN)), 1)
        self.assertIn("не читается", self.bot.to(ADMIN)[0].text)
        self.fake_site()
        run(bot.fetch_site(self.bot))
        self.assertIn("снова читается", self.bot.to(ADMIN)[-1].text)
        self.assertIsNone(S.fail_since)


class FakeGroupMsg:
    def __init__(self, text, chat_id=-1001, uid=777, title="Класс 9Д", sender_chat=None):
        self.text, self.sender_chat = text, sender_chat
        self.chat = SimpleNamespace(id=chat_id, title=title, type="supergroup")
        self.from_user = SimpleNamespace(id=uid)
        self.replies, self.kb = [], None

    async def answer(self, text, **kw):
        self.replies.append(text)
        self.kb = kw.get("reply_markup", self.kb)


class ClassChatTests(_World):
    CHAT, GROUP_ADMIN = -1001, 900

    def setUp(self):
        super().setUp()
        S.site = {"date": "Расписание уроков на 16 ноября", "classes": sched(8)["classes"]}   # 5а…6г
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Алгебра", "time": ""}]
        S.site["classes"]["11а гуманитарный профиль"] = [{"n": 1, "subject": "Право", "time": ""}]
        self.bot.members[(self.CHAT, self.GROUP_ADMIN)] = "administrator"

    def bind(self, text="/class 9д", uid=None):
        m = FakeGroupMsg(text, uid=uid or self.GROUP_ADMIN)
        run(handlers_user.chat_class(m, self.bot))
        return m

    def test_resolve_class(self):
        for text, expected in [("9д", "9д"), ("9 Д", "9д"), ("5a", "5а"), ("11а", "11а гуманитарный профиль"),
                               ("11", None), ("абв", None), ("", None), ("7я", None)]:
            self.assertEqual(bot.resolve_class(text), expected, text)

    def test_group_admin_binds_chat(self):
        m = self.bind()
        self.assertEqual(S.class_chats[self.CHAT]["cls"], "9д")
        self.assertIn("привязан к классу", m.replies[0])
        self.assertEqual(len(self.bot.photos), 1)   # сразу показали текущее расписание картинкой
        self.assertEqual(S.class_chats[self.CHAT]["seen"], bot.class_hash(S.site["date"], S.site["classes"]["9д"]))

    def test_regular_member_cannot_bind(self):
        m = self.bind(uid=555)
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn("только администраторы", m.replies[0])

    def test_bot_admin_can_bind_anywhere(self):
        self.bind(uid=ADMIN)
        self.assertIn(self.CHAT, S.class_chats)

    def test_anonymous_group_admin_can_bind(self):
        m = FakeGroupMsg("/class 9д", uid=1087968824)
        m.sender_chat = SimpleNamespace(id=self.CHAT)
        run(handlers_user.chat_class(m, self.bot))
        self.assertIn(self.CHAT, S.class_chats)

    def test_unknown_class_is_rejected(self):
        m = self.bind("/class 7я")
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn("Не нашёл класс", m.replies[0])

    def test_status_text_and_off(self):
        self.bind()
        self.assertIn("9д", self.bind("/class").replies[0])
        self.assertIn("Отвязал", self.bind("/class off").replies[0])
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn("не привязан", self.bind("/class").replies[0])

    def test_switch_format(self):
        self.bind()
        self.assertIn("текстом", self.bind("/class text").replies[0])
        self.assertEqual(S.class_chats[self.CHAT]["img"], 0)
        self.bind("/class image")
        self.assertEqual(S.class_chats[self.CHAT]["img"], 1)

    def test_switch_format_needs_binding(self):
        self.assertIn("Сначала привяжи", self.bind("/class text").replies[0])

    def test_schedule_command_and_flood_protection(self):
        self.bind()
        before = len(self.bot.photos)
        m = FakeGroupMsg("/image")
        run(handlers_user.chat_image(m, self.bot))
        run(handlers_user.chat_image(FakeGroupMsg("/image"), self.bot))   # сразу же ещё раз — игнор
        self.assertEqual(len(self.bot.photos), before + 1)
        S.chat_last.clear()
        run(handlers_user.chat_schedule(FakeGroupMsg("/schedule"), self.bot))
        self.assertTrue(any("9д" in x.text or "Алгебра" in x.text for x in self.bot.to(self.CHAT)))

    def test_command_in_unbound_chat_explains(self):
        m = FakeGroupMsg("/schedule", chat_id=-777)
        run(handlers_user.chat_schedule(m, self.bot))
        self.assertIn("не привязан", m.replies[0])

    def test_update_reaches_chat_once(self):
        self.bind()
        n = len(self.bot.photos)
        run(bot.notify_changes(self.bot))
        self.assertEqual(len(self.bot.photos), n, "расписание не менялось — молчим")
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        run(bot.notify_changes(self.bot))
        run(bot.notify_changes(self.bot))
        self.assertEqual(len(self.bot.photos), n + 1)
        self.assertIn("обновилось", self.bot.photos[-1].kw["caption"])

    def test_update_as_text(self):
        self.bind()
        self.bind("/class text")
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        run(bot.notify_changes(self.bot))
        self.assertIn("Геометрия", self.bot.to(self.CHAT)[-1].text)

    def test_two_chats_of_same_class_share_one_image_upload(self):
        # через /class так больше не привязать, но в старых базах такие дубли могли остаться
        for chat in (-1001, -1002):
            S.class_chats[chat] = {"cls": "9д", "seen": None, "img": 1, "title": ""}
        S.class_chats[-1001]["seen"] = S.class_chats[-1002]["seen"] = "old"
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        self.bot.photos.clear()
        run(bot.notify_changes(self.bot))
        self.assertEqual(len(self.bot.photos), 2)
        self.assertEqual(sum(isinstance(p.photo, bot.BufferedInputFile) for p in self.bot.photos), 1)  # второй — по file_id

    # ---------- один класс — одна группа ----------
    OTHER = -2002

    def bind_other(self, text="/class 9д", uid=None, chat=None):
        chat = chat or self.OTHER
        self.bot.members[(chat, self.GROUP_ADMIN)] = "administrator"
        m = FakeGroupMsg(text, chat_id=chat, uid=uid or self.GROUP_ADMIN, title="Другая группа")
        run(handlers_user.chat_class(m, self.bot))
        return m

    def test_class_taken_by_other_group_is_rejected(self):
        self.bind()
        m = self.bind_other()
        self.assertNotIn(self.OTHER, S.class_chats)
        self.assertEqual(S.class_chats[self.CHAT]["cls"], "9д")           # первая группа не пострадала
        self.assertIn("уже привязан к другой группе", m.replies[0])
        self.assertIn("администратору", m.replies[0])
        self.assertEqual(len(self.bot.photos), 1, "во вторую группу расписание не уходит")

    def test_rejection_shows_admin_contact_if_set(self):
        self.bind()
        saved = bot.ADMIN_CONTACT
        try:
            bot.ADMIN_CONTACT = ""
            self.assertNotIn("@", self.bind_other().replies[0])
            bot.ADMIN_CONTACT = "@school_admin"
            self.assertIn("@school_admin", self.bind_other().replies[0])
        finally:
            bot.ADMIN_CONTACT = saved

    def test_taken_class_can_be_found_with_any_spelling(self):
        self.bind()
        for text in ("/class 9Д", "/class 9 д", "/class 9d"):
            self.bind_other(text)
        self.assertNotIn(self.OTHER, S.class_chats)

    def test_rebinding_same_class_in_same_chat_is_allowed(self):
        self.bind()
        m = self.bind()
        self.assertIn("привязан к классу", m.replies[0])
        self.assertEqual(S.class_chats[self.CHAT]["cls"], "9д")

    def test_switch_to_taken_class_keeps_old_binding(self):
        self.bind()
        self.bind_other("/class 5а")
        m = self.bind_other("/class 9д")
        self.assertEqual(S.class_chats[self.OTHER]["cls"], "5а")
        self.assertIn("5а", m.replies[0])      # сказали, что чат остаётся на прежнем классе

    def test_other_class_is_still_free(self):
        self.bind()
        self.bind_other("/class 5а")
        self.assertEqual(S.class_chats[self.OTHER]["cls"], "5а")

    def test_bot_admin_is_also_blocked_but_gets_hint(self):
        self.bind()
        m = self.bind_other(uid=ADMIN)
        self.assertNotIn(self.OTHER, S.class_chats)
        self.assertIn("/chats", m.replies[0])

    def test_group_can_unbind_itself_and_class_gets_free(self):
        self.bind()
        self.bind("/class off")
        self.bind_other()
        self.assertEqual(S.class_chats[self.OTHER]["cls"], "9д")

    def test_admin_unbinds_via_panel_and_class_gets_free(self):
        self.bind()
        m = FakeGroupMsg("/chats", uid=ADMIN)
        run(handlers_admin.chats_cmd(m))
        self.assertIn(f"a:chd:{self.CHAT}", [d for _, d in buttons_of(m.kb)])

        cb = FakeCallback(f"a:chd:{self.CHAT}")                   # спросил подтверждение, пока ничего не сняли
        run(bot.admin_cb(cb, self.bot))
        self.assertIn("Отвязать", cb.edits[-1])
        self.assertIn(self.CHAT, S.class_chats)

        cb = FakeCallback(f"a:chu:{self.CHAT}")
        run(bot.admin_cb(cb, self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn("отвязал", self.bot.to(self.CHAT)[-1].text)  # группа получила уведомление
        self.assertIn("Классных чатов нет", cb.edits[-1])

        self.bind_other()                                          # класс свободен
        self.assertEqual(S.class_chats[self.OTHER]["cls"], "9д")

    def test_panel_unbind_survives_restart_and_stale_button(self):
        self.bind()
        run(bot.admin_cb(FakeCallback(f"a:chu:{self.CHAT}"), self.bot))
        S.class_chats = {}
        state.reload_state()
        self.assertNotIn(self.CHAT, S.class_chats)
        cb = FakeCallback(f"a:chu:{self.CHAT}")                    # старая кнопка — не падаем
        run(bot.admin_cb(cb, self.bot))
        self.assertIn("уже отвязан", cb.answers[-1])

    def test_panel_unbind_works_if_bot_was_kicked(self):
        self.bind()
        self.bot.fail[self.CHAT] = bot.TelegramForbiddenError(method=None, message="Forbidden: bot was kicked")
        run(bot.admin_cb(FakeCallback(f"a:chu:{self.CHAT}"), self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)

    def test_only_admin_can_use_panel_buttons(self):
        self.bind()
        cb = FakeCallback(f"a:chu:{self.CHAT}", uid=555)
        run(bot.admin_cb(cb, self.bot))
        self.assertIn(self.CHAT, S.class_chats)

    def test_unbind_command(self):
        self.bind()
        m = FakeGroupMsg("/unbind 9Д", uid=ADMIN)
        run(handlers_admin.unbind_cmd(m, self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn("отвязан", m.replies[0])
        m = FakeGroupMsg("/unbind 9д", uid=ADMIN)
        run(handlers_admin.unbind_cmd(m, self.bot))
        self.assertIn("ни к какому чату", m.replies[0])

    def test_panel_has_chats_button(self):
        self.bind()
        self.assertIn(("💬 Классные чаты (1)", "a:chl"), buttons_of(bot.admin_kb()))

    def test_legacy_duplicates_are_marked_in_list(self):
        for chat in (-1001, -1002):
            S.class_chats[chat] = {"cls": "9д", "seen": None, "img": 1, "title": "x"}
        text, _ = bot.chats_view()
        self.assertEqual(text.count("⚠️"), 2)

    def test_kicked_bot_is_forgotten_on_send_error(self):
        self.bind()
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        self.bot.fail[self.CHAT] = bot.TelegramForbiddenError(method=None, message="Forbidden: bot was kicked")
        run(bot.notify_changes(self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)

    def test_supergroup_migration_rebinds_chat(self):
        self.bind()
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        self.bot.fail[self.CHAT] = bot.TelegramMigrateToChat(method=None, message="migrated", migrate_to_chat_id=-100999)
        n = len(self.bot.photos)
        run(bot.notify_changes(self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)
        self.assertIn(-100999, S.class_chats)
        self.assertEqual(self.bot.photos[-1].chat_id, -100999)
        self.assertEqual(len(self.bot.photos), n + 1)

    def test_class_missing_from_schedule_is_skipped(self):
        self.bind()
        del S.site["classes"]["9д"]
        run(bot.notify_changes(self.bot))   # не падает
        self.assertIn(self.CHAT, S.class_chats)

    def test_no_update_during_maintenance(self):
        self.bind()
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Геометрия", "time": ""}]
        S.maintenance = True
        n = len(self.bot.photos)
        run(bot.notify_changes(self.bot))
        self.assertEqual(len(self.bot.photos), n)
        S.maintenance = False
        run(bot.notify_changes(self.bot))   # после тех. работ — всё накопленное
        self.assertEqual(len(self.bot.photos), n + 1)

    def test_bindings_survive_restart(self):
        self.bind()
        S.class_chats = {}
        state.reload_state()
        self.assertEqual(S.class_chats[self.CHAT]["cls"], "9д")

    def test_removed_from_group_forgets_binding(self):
        self.bind()
        ev = SimpleNamespace(chat=SimpleNamespace(id=self.CHAT),
                             old_chat_member=SimpleNamespace(status="member"),
                             new_chat_member=SimpleNamespace(status="kicked"))
        run(handlers_user.bot_membership(ev, self.bot))
        self.assertNotIn(self.CHAT, S.class_chats)

    def test_greets_when_added_to_group(self):
        ev = SimpleNamespace(chat=SimpleNamespace(id=-555), old_chat_member=SimpleNamespace(status="left"),
                             new_chat_member=SimpleNamespace(status="member"))
        run(handlers_user.bot_membership(ev, self.bot))
        self.assertIn("/class", self.bot.to(-555)[0].text)

    def test_admin_lists_chats(self):
        self.bind()
        m = FakeGroupMsg("/chats", uid=ADMIN)
        run(handlers_admin.chats_cmd(m))
        self.assertIn("9д", m.replies[0])
        self.assertIn("Классных чатов: 1", bot.status_text())

    def test_maintenance_middleware_is_silent_in_groups(self):
        S.maintenance = True
        mw, called = bot.Maintenance(), []

        async def handler(event, data):
            called.append(1)
        msg = bot.Message.model_construct() if hasattr(bot.Message, "model_construct") else bot.Message()
        blocked = S.stats["blocked"]
        group = {"event_from_user": SimpleNamespace(id=555), "event_chat": SimpleNamespace(type="supergroup")}
        run(mw(handler, msg, group))
        self.assertEqual(called, [])                       # обработчик не вызван...
        self.assertEqual(S.stats["blocked"], blocked)      # ...и болтовню в группе не считаем «отказами»


class FakeInline:
    def __init__(self, query, uid=PUPIL):
        self.query, self.from_user = query, SimpleNamespace(id=uid)
        self.answered = None

    async def answer(self, results, **kw):
        self.answered = (results, kw)


class InlineTests(_World):
    def setUp(self):
        super().setUp()
        S.site = {"date": "Расписание уроков на 16 ноября", "classes": sched(8)["classes"]}
        S.site["classes"]["9д"] = [{"n": 1, "subject": "Алгебра", "time": ""}, {"n": 2, "subject": "Физика", "time": ""}]
        S.users[PUPIL] = "5а"

    def results(self, q, uid=PUPIL, **kw):
        return run(bot.inline_results(self.bot, uid, q, **kw))

    def test_class_gives_two_photos_and_text(self):
        items = self.results("9д")
        self.assertEqual([i["kind"] for i in items], ["photo", "photo", "article"])
        self.assertIn("светлая", items[0]["title"])
        self.assertIn("тёмная", items[1]["title"])
        self.assertIn("2 урока", items[0]["description"])
        self.assertIn("Алгебра", items[2]["text"])
        self.assertTrue(all(i["file_id"] for i in items[:2]))

    def test_images_are_uploaded_once_and_service_message_deleted(self):
        self.results("9д")
        self.assertEqual(len(self.bot.photos), 2)
        self.assertEqual({p.chat_id for p in self.bot.photos}, {ADMIN})
        self.assertEqual(len(self.bot.deleted), 2)   # служебные сообщения убраны
        self.results("9д")
        self.results("9 Д")
        self.assertEqual(len(self.bot.photos), 2, "повторно ничего не грузим — file_id уже есть")

    def test_storage_chat_can_be_configured(self):
        saved = bot.INLINE_STORAGE_ENV
        bot.INLINE_STORAGE_ENV = "-100777"
        self.addCleanup(lambda: setattr(bot, "INLINE_STORAGE_ENV", saved))
        self.results("9д")
        self.assertEqual({p.chat_id for p in self.bot.photos}, {-100777})

    def test_empty_query_shows_own_class(self):
        items = self.results("")
        self.assertIn("5а", items[-1]["title"])

    def test_empty_query_without_class_gives_hint(self):
        items = self.results("", uid=12345)
        self.assertEqual(len(items), 1)
        self.assertIn("Напиши класс", items[0]["title"])

    def test_grade_lists_parallel_as_text(self):
        items = self.results("5")
        self.assertEqual([i["title"] for i in items], [f"📝 5{c}" for c in "абвг"])
        self.assertTrue(all(i["kind"] == "article" for i in items))
        self.assertEqual(self.bot.photos, [])

    def test_unknown_class(self):
        items = self.results("7я")
        self.assertIn("не найден", items[0]["title"])

    def test_text_only_mode_uploads_nothing(self):
        items = self.results("9д", with_photos=False)
        self.assertEqual([i["kind"] for i in items], ["article"])
        self.assertEqual(self.bot.photos, [])

    def test_upload_failure_falls_back_to_text(self):
        self.bot.fail[ADMIN] = RuntimeError("storage chat недоступен")
        items = self.results("9д")
        self.assertEqual([i["kind"] for i in items], ["article"])

    def test_maintenance(self):
        S.maintenance = True
        self.assertIn("технические работы", self.results("9д")[0]["title"])
        self.assertIn("9д", self.results("9д", uid=ADMIN)[0]["title"])

    def test_no_schedule_yet(self):
        S.site = {"date": "", "classes": {}}
        self.assertIn("не загружено", self.results("9д")[0]["title"])

    def test_inline_handler_answers(self):
        q = FakeInline("9д")
        run(bot.inline_handler(q, self.bot))
        results, kw = q.answered
        self.assertEqual(len(results), 3)
        self.assertFalse(kw["is_personal"])
        q = FakeInline("")
        run(bot.inline_handler(q, self.bot))
        self.assertTrue(q.answered[1]["is_personal"])   # без запроса ответ зависит от пользователя

    def test_lessons_word(self):
        self.assertEqual([bot._lessons_word(n) for n in (1, 2, 5, 11, 12, 21, 22, 25)],
                         ["урок", "урока", "уроков", "уроков", "уроков", "урок", "урока", "уроков"])


class OnErrorTests(unittest.TestCase):
    def _fire(self, exc):
        cb = FakeCallback("s:notify")
        run(bot.on_error(SimpleNamespace(exception=exc, update=SimpleNamespace(callback_query=cb))))
        return cb

    def test_stale_callback_is_silent(self):
        cb = self._fire(bot.TelegramBadRequest(method=None, message="Bad Request: query is too old and response timeout expired"))
        self.assertEqual(cb.answers, [])

    def test_real_error_still_shows_toast(self):
        cb = self._fire(RuntimeError("boom"))
        self.assertIn("Что-то пошло не так", cb.answers[-1])


if __name__ == "__main__":
    unittest.main()
