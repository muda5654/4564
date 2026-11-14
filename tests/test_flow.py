"""Сценарий админа целиком: на сайте 2 расписания -> бот пишет админу -> админ жмёт 14 или 16 -> ученики получают нужное.
Запуск: python -m unittest discover -s tests -v"""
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


class FakeCallback:
    def __init__(self, data, uid=ADMIN):
        self.data, self.from_user = data, SimpleNamespace(id=uid)
        self.answers, self.edits = [], []
        self.message = SimpleNamespace(edit_text=self._edit, answer=self._noop)

    async def _edit(self, text, **kw):
        self.edits.append(text)

    async def _noop(self, *a, **k):
        pass

    async def answer(self, text=None, **kw):
        self.answers.append(text)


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
                raise bot.TelegramBadRequest("Bad Request: wrong file identifier specified")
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


if __name__ == "__main__":
    unittest.main()