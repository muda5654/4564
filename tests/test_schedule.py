"""Запуск: python -m unittest discover -s tests -v   (из корня проекта)"""
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("ADMIN_ID", "1")
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")

import db  # noqa: E402
import bot as state  # noqa: E402
from schedule import (class_date, find_conflicts, format_all, format_text, grades_range,  # noqa: E402
                      live_lesson, merge_schedules, norm_class, parse_date, parse_site, render_image,
                      short_date, subject_kind)

REF = date(2026, 11, 14)


def table(classes: dict) -> str:
    """Таблица как на сайте школы: шапка с классами и строки [№][предмет] на каждый класс."""
    names = list(classes)
    head = "<tr><td>Начало урока</td>" + "".join(f"<td>{n}</td><td></td>" for n in names) + "</tr>"
    rows = []
    for i in range(max(len(v) for v in classes.values())):
        cells = "<td>8.30-9.15</td>"
        for n in names:
            subj = classes[n][i] if i < len(classes[n]) else ""
            cells += f"<td>{i + 1}</td><td>{subj}</td>"
        rows.append(f"<tr>{cells}</tr>")
    return f"<table>{head}{''.join(rows)}</table>"


MIDDLE = {"5а": ["Математика 101", "Русский 102"], "6б": ["История 103", "Физика 104"]}
HIGH_14 = {"9а": ["Физика 306", "Химия 205"], "10б": ["Алгебра 310", "Геометрия 311"], "11а": ["МХК 101", "Ин. яз. 107"]}
HIGH_16 = {"9а": ["Литература 312", "История 206"], "10б": ["Информатика 304", "Физика 305"], "11а": ["Алгебра 313", "Химия 205"]}


class ParserTests(unittest.TestCase):
    def test_single_schedule_still_works(self):
        html = f"<p>Расписание уроков на 14 ноября</p>{table(MIDDLE)}{table(HIGH_14)}"
        res = parse_site(html, REF)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["key"], "2026-11-14")
        self.assertEqual(set(res[0]["classes"]), {"5а", "6б", "9а", "10б", "11а"})
        self.assertEqual(res[0]["classes"]["9а"][0]["subject"], "Физика 306")
        self.assertEqual(res[0]["classes"]["9а"][0]["time"], "8.30-9.15")

    def test_two_schedules_for_high_school_are_not_mixed(self):
        """Главный баг: раньше уроки 14-го и 16-го склеивались в один список."""
        html = (f"<h3>Расписание уроков на 14 ноября</h3>{table(MIDDLE)}{table(HIGH_14)}"
                f"<h3>Расписание уроков на 16 ноября</h3>{table(HIGH_16)}")
        res = parse_site(html, REF)
        self.assertEqual([s["key"] for s in res], ["2026-11-14", "2026-11-16"])
        s14, s16 = res
        self.assertEqual([l["subject"] for l in s14["classes"]["9а"]], ["Физика 306", "Химия 205"])
        self.assertEqual([l["subject"] for l in s16["classes"]["9а"]], ["Литература 312", "История 206"])
        self.assertEqual(set(s16["classes"]), {"9а", "10б", "11а"})
        self.assertIn("5а", s14["classes"])
        self.assertEqual(set(find_conflicts(res)), {"9а", "10б", "11а"})

    def test_heading_split_across_tags(self):
        html = (f"<p><strong>Расписание уроков на</strong> <span>14 ноября</span></p>{table(HIGH_14)}"
                f"<p>Расписание уроков на<br>16.11.2026</p>{table(HIGH_16)}")
        self.assertEqual([s["key"] for s in parse_site(html, REF)], ["2026-11-14", "2026-11-16"])

    def test_heading_inside_table_row(self):
        names = list(HIGH_14)
        def block(title, data):
            inner = table(data)[len("<table>"):-len("</table>")]
            return f'<tr><td colspan="{1 + 2 * len(names)}">{title}</td></tr>{inner}'
        html = f"<table>{block('Расписание уроков на 14 ноября', HIGH_14)}{block('Расписание уроков на 16 ноября', HIGH_16)}</table>"
        res = parse_site(html, REF)
        self.assertEqual([s["key"] for s in res], ["2026-11-14", "2026-11-16"])
        self.assertEqual(res[1]["classes"]["11а"][0]["subject"], "Алгебра 313")

    def test_same_date_in_several_tables_is_merged(self):
        html = f"<p>Расписание уроков на 14 ноября</p>{table(MIDDLE)}{table(HIGH_14)}"
        self.assertEqual(len(parse_site(html, REF)), 1)

    def test_no_heading_falls_back_to_default_label(self):
        res = parse_site(table(MIDDLE), REF)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["date"], "Расписание уроков")

    def test_weekday_in_brackets_kept_in_label(self):
        res = parse_site(f"<p>Расписание уроков на 14 ноября (суббота)</p>{table(MIDDLE)}", REF)
        self.assertEqual(res[0]["date"], "Расписание уроков на 14 ноября (суббота)")
        self.assertEqual(res[0]["key"], "2026-11-14")

    def test_no_classes_raises(self):
        with self.assertRaises(ValueError):
            parse_site("<p>Расписание уроков на 14 ноября</p><table><tr><td>x</td></tr></table>", REF)

    def test_lessons_without_number_become_extra(self):
        html = ("<p>Расписание уроков на 14 ноября</p><table><tr><td>Начало урока</td><td>9а</td><td></td></tr>"
                "<tr><td>8.30</td><td>1</td><td>Физика 306</td></tr><tr><td></td><td></td><td>ВД РМГ 213</td></tr></table>")
        lessons = parse_site(html, REF)[0]["classes"]["9а"]
        self.assertEqual(lessons[0]["extra"], ["ВД РМГ 213"])


class HelpersTests(unittest.TestCase):
    def test_norm_class(self):
        self.assertEqual(norm_class("9 a"), "9а")  # латинская a -> кириллическая а
        self.assertEqual(norm_class("11а гуманитарный профиль"), "11а гуманитарный профиль")
        self.assertIsNone(norm_class("8.30"))
        self.assertIsNone(norm_class("Начало урока"))

    def test_parse_date(self):
        self.assertEqual(parse_date("на 16 ноября", REF), date(2026, 11, 16))
        self.assertEqual(parse_date("на 16.11", REF), date(2026, 11, 16))
        self.assertEqual(parse_date("на 31 декабря", date(2027, 1, 2)), date(2026, 12, 31))
        self.assertIsNone(parse_date("на завтра", REF))

    def test_short_date_and_grades(self):
        self.assertEqual(short_date("Расписание уроков на 14 ноября"), "14 ноября")
        self.assertEqual(grades_range(["5а", "6б", "7а", "9а", "11а"]), "5–7, 9, 11")


def two_schedules():
    return parse_site(f"<h3>Расписание уроков на 14 ноября</h3>{table(MIDDLE)}{table(HIGH_14)}"
                      f"<h3>Расписание уроков на 16 ноября</h3>{table(HIGH_16)}", REF)


class MergeTests(unittest.TestCase):
    def test_pick_14_publishes_14_and_keeps_unique_classes(self):
        res = merge_schedules(two_schedules(), "2026-11-14")
        self.assertEqual(res["classes"]["9а"][0]["subject"], "Физика 306")
        self.assertIn("5а", res["classes"])
        self.assertEqual(res["date"], "Расписание уроков на 14 ноября")
        self.assertNotIn("dates", res)

    def test_pick_16_publishes_16_for_high_school_and_keeps_14_for_middle(self):
        res = merge_schedules(two_schedules(), "2026-11-16")
        self.assertEqual(res["classes"]["9а"][0]["subject"], "Литература 312")
        self.assertEqual(class_date(res, "9а"), "Расписание уроков на 16 ноября")
        self.assertEqual(class_date(res, "5а"), "Расписание уроков на 14 ноября")  # у 5–8 других вариантов нет
        self.assertIn("Расписание уроков на 14 ноября", format_all(res)[0])

    def test_unresolved_conflict_keeps_previous_and_publishes_rest(self):
        prev = {"date": "Расписание уроков на 12 ноября", "classes": {"9а": [{"n": 1, "subject": "Старое", "time": ""}]}}
        res = merge_schedules(two_schedules(), None, fallback=prev)
        self.assertEqual(res["classes"]["9а"][0]["subject"], "Старое")
        self.assertEqual(class_date(res, "9а"), "Расписание уроков на 12 ноября")
        self.assertNotIn("10б", res["classes"])   # раньше его не было — пока не показываем
        self.assertIn("5а", res["classes"])       # без конфликта — публикуется сразу

    def test_format_text(self):
        text = format_text("9а", "Расписание уроков на 14 ноября", two_schedules()[0]["classes"]["9а"])
        self.assertIn("Физика 306", text)
        self.assertNotIn("Литература", text)


class PublishFlowTests(unittest.TestCase):
    """Вся цепочка: сайт -> конфликт -> выбор админа -> то, что видят ученики."""

    @classmethod
    def setUpClass(cls):
        db.init()

    def setUp(self):
        for k in ("site", "site_all", "site_choice", "site_prompt", "archive"):
            db.kv_set(k, None)
        state.S.site = {"date": "", "classes": {}}
        state.S.site_all, state.S.site_choice, state.S.site_prompt = [], None, None
        state.S.archive, state.S.mode, state.S.file = {}, "site", None

    def test_pending_then_pick_14(self):
        state.set_site_schedules(two_schedules())
        self.assertTrue(state.S.site_pending)
        self.assertIn("5а", state.S.site["classes"])          # неконфликтные классы уже опубликованы
        self.assertNotIn("9а", state.S.site["classes"])       # а 9–11 ждут выбора
        state.choose_schedule("2026-11-14")
        self.assertFalse(state.S.site_pending)
        self.assertEqual(state.S.site["classes"]["9а"][0]["subject"], "Физика 306")

    def test_pick_16(self):
        state.set_site_schedules(two_schedules())
        state.choose_schedule("2026-11-16")
        self.assertEqual(state.S.site["classes"]["9а"][0]["subject"], "Литература 312")
        self.assertEqual(state.S.site["classes"]["11а"][0]["subject"], "Алгебра 313")

    def test_choice_survives_content_update_but_not_new_date(self):
        state.set_site_schedules(two_schedules())
        state.choose_schedule("2026-11-16")
        changed = two_schedules()
        changed[1]["classes"]["9а"][0]["subject"] = "Новый предмет"
        state.set_site_schedules(changed)
        self.assertFalse(state.S.site_pending)
        self.assertEqual(state.S.site["classes"]["9а"][0]["subject"], "Новый предмет")  # правка 16-го дошла
        third = two_schedules() + [{"key": "2026-11-18", "date": "Расписание уроков на 18 ноября",
                                    "classes": {"9а": [{"n": 1, "subject": "Третье", "time": ""}]}}]
        state.set_site_schedules(third)
        self.assertTrue(state.S.site_pending)                 # появилась третья дата — спрашиваем заново
        self.assertEqual(state.S.site["classes"]["9а"][0]["subject"], "Новый предмет")  # пока без изменений

    def test_keep_option_stops_asking(self):
        state.set_site_schedules(two_schedules())
        state.choose_schedule("keep")
        self.assertFalse(state.S.site_pending)

    def test_one_schedule_is_published_without_questions(self):
        state.set_site_schedules(two_schedules()[:1])
        self.assertFalse(state.S.site_pending)
        self.assertIn("9а", state.S.site["classes"])

    def test_state_survives_restart(self):
        state.set_site_schedules(two_schedules())
        state.choose_schedule("2026-11-16")
        state.S.site, state.S.site_all, state.S.site_choice = {}, [], None
        state.reload_state()
        self.assertEqual(state.S.site["classes"]["9а"][0]["subject"], "Литература 312")
        self.assertFalse(state.S.site_pending)


class ImageTests(unittest.TestCase):
    LESSONS = [{"n": i, "subject": sub, "time": ""} for i, sub in
               enumerate(["Алгебра 310", "Русский язык 311", "---", "Физика 306", "Ин. яз. 107"], 1)]
    BELLS = [(510, 555), (565, 610), (625, 670), (685, 730), (745, 790)]   # 8:30-9:15, 9:25-10:10, ...
    IMG = b"\xff\xd8\xff"   # начало любого JPEG-файла

    def test_live_lesson_during_lesson(self):
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 8 * 60 + 40), (1, "now", 35))
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 9 * 60 + 30), (2, "now", 40))

    def test_live_lesson_on_break_points_to_next(self):
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 9 * 60 + 20), (2, "next", 5))

    def test_live_lesson_before_first_and_after_last(self):
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 7 * 60 + 50), (1, "next", 40))
        self.assertIsNone(live_lesson(self.LESSONS, self.BELLS, 13 * 60 + 10))   # 5-й урок кончился в 13:10
        self.assertIsNone(live_lesson([], self.BELLS, 9 * 60))

    def test_live_lesson_boundaries(self):
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 9 * 60 + 15)[:2], (2, "next"))  # звонок с урока: уже перемена
        self.assertEqual(live_lesson(self.LESSONS, self.BELLS, 8 * 60 + 30)[:2], (1, "now"))   # звонок на урок: идёт

    def test_subject_kind(self):
        for name, kind in [("Алгебра 310", "math"), ("ВиС 315", "math"), ("Русский язык 311", "lang"),
                           ("Физика 306", "sci"), ("История 206", "hum"), ("Ин. яз. 209 107", "fl"),
                           ("Физкультура 218", "pe"), ("ВД РоВ 102", "other"), ("Сервис", "other")]:
            self.assertEqual(subject_kind(name), kind, name)

    def test_render_all_variants_give_image(self):
        times = {i: f"{a // 60}:{a % 60:02d}–{b // 60}:{b % 60:02d}" for i, (a, b) in enumerate(self.BELLS, 1)}
        seen = set()
        for dark in (False, True):
            for live in (None, (1, "now", 20), (4, "next", 5)):
                png = render_image("9д", "Расписание уроков на 16 ноября", self.LESSONS, dark=dark, live=live, times=times)
                self.assertTrue(png.startswith(self.IMG))
                seen.add(png)
        self.assertEqual(len(seen), 6, "тема и подсветка должны менять картинку")

    def test_render_edge_cases(self):
        long_cls = "11а гуманитарный профиль"
        extra = [{"n": 1, "subject": "Очень длинное название предмета " * 4, "time": "", "extra": ["Внеурочка " * 8]}]
        for lessons in ([], extra, [{"n": 0, "subject": "Без номера", "time": ""}]):
            for dark in (False, True):
                self.assertTrue(render_image(long_cls, "Расписание уроков на 14 ноября (суббота)", lessons,
                                             dark=dark, live=(1, "now", 3)).startswith(self.IMG))

    def test_site_time_is_not_overwritten_by_bells(self):
        lessons = [{"n": 1, "subject": "Алгебра", "time": "9.00-9.45"}]
        a = render_image("9а", "d", lessons, times={1: "8:30–9:15"})
        b = render_image("9а", "d", lessons, times={1: "7:00–7:45"})
        self.assertEqual(a, b)   # время с сайта главнее расписания звонков


if __name__ == "__main__":
    unittest.main()