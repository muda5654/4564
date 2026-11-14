"""Расписание: парсинг сайта (в том числе несколько расписаний на одной странице),
файл от админа, слияние расписаний на разные даты и текстовый вывод.

Формат одного расписания везде одинаковый:
    {"key": "2026-11-14", "date": "Расписание уроков на 14 ноября",
     "classes": {"9а": [{"n": 1, "subject": "Физика 306", "time": "8.30-9.15"}, ...]}}
У «опубликованного» расписания ещё может быть "dates": {класс: подпись даты} — когда у разных
классов разные даты (например, 5–8 классы на 14-е, а 9–11 на 16-е).
"""
import hashlib
import io
import html as html_lib
import json
import re
from collections import Counter
from functools import lru_cache
from datetime import date as _date

from bs4 import BeautifulSoup, NavigableString
from PIL import Image, ImageDraw, ImageFont

WINDOW = "окно"
DEFAULT_LABEL = "Расписание уроков"

CLASS_RE = re.compile(r"^(\d{1,2})\s*([а-яёa-z])(?:\s+(.+))?$", re.I)
LAT2CYR = str.maketrans("abcekmhopxyABCEKMHOPXY", "авсекмнорхуАВСЕКМНОРХУ")

_MONTHS = [("янв", 1), ("фев", 2), ("мар", 3), ("апр", 4), ("мая", 5), ("май", 5), ("июн", 6),
           ("июл", 7), ("авг", 8), ("сен", 9), ("окт", 10), ("ноя", 11), ("дек", 12)]
_MONTH_ALT = "|".join(p for p, _ in _MONTHS)


@lru_cache(maxsize=4096)
def norm_class(text: str):
    """'5 а' / '5a' / '11а гуманитарный профиль' -> '5а' / '11а гуманитарный профиль'. Не класс -> None."""
    t = " ".join(text.split()).translate(LAT2CYR).lower()
    m = CLASS_RE.match(t)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)}" + (f" {m.group(3)}" if m.group(3) else "")


def grade_of(cls: str) -> int:
    m = re.match(r"\d+", cls)
    return int(m.group()) if m else 99


def class_sort_key(cls: str):
    return grade_of(cls), cls


# ---------- даты ----------
def parse_date(text: str, ref: _date):
    """'Расписание уроков на 8 октября' / 'на 08.10.2026' -> date. Не нашли -> None.
    Если года нет — берём ближайший к ref."""
    t = (text or "").lower()
    day = month = year = None
    m = re.search(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
    else:
        m = re.search(r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{4}))?", t)
        if m:
            day = int(m.group(1))
            month = next((n for p, n in _MONTHS if m.group(2).startswith(p)), None)
            year = int(m.group(3)) if m.group(3) else None
    if not day or not month:
        return None
    if year is not None and year < 100:
        year += 2000
    best = None
    for y in ([year] if year else [ref.year - 1, ref.year, ref.year + 1]):
        try:
            d = _date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    return best


def date_key(label: str, ref: _date) -> str:
    """Стабильный ключ расписания: '2026-11-14', а если дату не распознали — сам текст."""
    d = parse_date(label, ref)
    return d.isoformat() if d else " ".join(label.lower().split())


def short_date(label: str) -> str:
    """'Расписание уроков на 14 ноября' -> '14 ноября' (для кнопок и сообщений админу)."""
    return re.sub(r"^\s*Расписание(\s+уроков)?\s+на\s+", "", label or "", flags=re.I).strip() or (label or "—")


# ---------- парсинг сайта ----------
_HEAD_RE = re.compile(r"Расписание(?:\s+уроков)?\s+на\s+([^\n]{1,80})", re.I)
_DATE_PART_RE = re.compile(
    rf"\d{{1,2}}\.\d{{1,2}}(?:\.\d{{2,4}})?|\d{{1,2}}\s+(?:{_MONTH_ALT})[а-яё]*(?:\s+\d{{4}})?", re.I)
_MARK = "\ue000"  # служебный символ: на его место подставляются таблицы при разборе текста страницы
_TOKEN_RE = re.compile(rf"{_MARK}(\d+){_MARK}|{_HEAD_RE.pattern}", re.I)


def _date_label(tail: str) -> str:
    """Хвост заголовка после «Расписание уроков на» -> аккуратная подпись."""
    tail = " ".join(tail.split())
    m = _DATE_PART_RE.search(tail)
    if m:
        core = " ".join(m.group().split())
        wd = re.match(r"\s*\(([а-яё]+)\)", tail[m.end():], re.I)  # «14 ноября (суббота)»
        return f"{DEFAULT_LABEL} на {core}" + (f" ({wd.group(1)})" if wd else "")
    return f"{DEFAULT_LABEL} на {re.split(r'[.,;:(]', tail)[0].strip()[:40]}".rstrip()


def table_to_grid(table):
    """Таблица -> двумерный список строк с учётом colspan/rowspan."""
    pending, grid = {}, []
    for r, tr in enumerate(table.find_all("tr")):
        row, c = [], 0

        def fill():
            nonlocal c
            while (r, c) in pending:
                row.append(pending.pop((r, c)))
                c += 1

        for cell in tr.find_all(["td", "th"]):
            fill()
            text = " ".join(cell.get_text(" ", strip=True).split())
            try:
                cs = max(1, int(cell.get("colspan", 1)))
                rs = max(1, int(cell.get("rowspan", 1)))
            except ValueError:
                cs = rs = 1
            for i in range(cs):
                val = text if i == 0 else ""
                row.append(val)
                for j in range(1, rs):
                    pending[(r + j, c)] = val
                c += 1
        fill()
        grid.append(row)
    return grid


def _grid_sections(grid):
    """Делит таблицу, если внутри неё есть строки-заголовки «Расписание уроков на …».
    -> [(подпись или None, строки)]. None — подпись берётся из текста перед таблицей."""
    parts, label, rows = [], None, []
    for row in grid:
        text = " ".join(c for c in row if c)
        m = _HEAD_RE.search(text)
        if m and not any(norm_class(c) for c in row if c):
            if rows:
                parts.append((label, rows))
            label, rows = _date_label(m.group(1)), []
        else:
            rows.append(row)
    if rows:
        parts.append((label, rows))
    return parts


def _parse_rows(rows) -> dict:
    """Строки таблицы -> {класс: [уроки]}. Классы лежат блоками по колонкам: [№][предмет] на каждый класс."""
    classes, groups = {}, []  # groups: (колонка номера урока, класс, колонка времени)
    for row in rows:
        heads = [(i, norm_class(t)) for i, t in enumerate(row) if t and norm_class(t)]
        if heads:
            tcols = [i for i, t in enumerate(row) if "начало урока" in t.lower()]
            groups = []
            for i, name in heads:
                left = [t for t in tcols if t < i]
                groups.append((i, name, max(left) if left else None))
                classes.setdefault(name, [])
            continue
        for i, name, tc in groups:
            num = row[i] if i < len(row) else ""
            subj = row[i + 1] if i + 1 < len(row) else ""
            tm = row[tc] if tc is not None and tc < len(row) else ""
            lessons = classes[name]
            if num.isdigit():
                lessons.append({"n": int(num), "subject": subj, "time": tm})
            elif subj:  # строка без номера (внеурочка и т.п.)
                if lessons:
                    lessons[-1].setdefault("extra", []).append(subj)
                else:
                    lessons.append({"n": 0, "subject": subj, "time": tm})
    return classes


def parse_site(html: str, ref: _date = None) -> list:
    """HTML страницы -> список расписаний, по одному на каждую дату, по порядку дат.
    Каждая таблица относится к ближайшему заголовку «Расписание уроков на …» над ней;
    таблицы с одной датой склеиваются. Если на странице расписание одно — список из одного элемента."""
    ref = ref or _date.today()
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    grids = []
    for table in soup.find_all("table"):
        if table.find_parent("table"):  # вложенные таблицы разбираются вместе с внешней
            continue
        grids.append(table_to_grid(table))
        table.replace_with(NavigableString(f"\n{_MARK}{len(grids) - 1}{_MARK}\n"))
    text = soup.get_text("\n")

    found, orphans, label = [], [], None  # found: (подпись, {класс: уроки}); orphans — таблицы до первого заголовка
    for m in _TOKEN_RE.finditer(text):
        if m.group(1) is not None:
            for sub_label, rows in _grid_sections(grids[int(m.group(1))]):
                classes = _parse_rows(rows)
                label = sub_label or label
                if not classes:
                    continue
                (found if label else orphans).append((label, classes) if label else classes)
        else:
            label = _date_label(m.group(2))
        if label and orphans:
            found += [(label, c) for c in orphans]
            orphans.clear()
    found += [(DEFAULT_LABEL, c) for c in orphans]

    merged = {}
    for lab, classes in found:
        sch = merged.setdefault(date_key(lab, ref), {"key": date_key(lab, ref), "date": lab, "classes": {}})
        for name, lessons in classes.items():
            sch["classes"].setdefault(name, lessons)  # повтор класса в той же дате — берём первый
    schedules = [s for s in merged.values() if s["classes"]]
    if not schedules:
        raise ValueError("На странице не найдено ни одного класса")
    schedules.sort(key=lambda s: s["key"] if re.match(r"\d{4}-\d\d-\d\d$", s["key"]) else "9999")
    return schedules


# ---------- несколько расписаний: конфликты и слияние ----------
def class_date(sch: dict, cls: str) -> str:
    """Подпись даты для конкретного класса (у «опубликованного» расписания даты могут различаться)."""
    return sch.get("dates", {}).get(cls) or sch.get("date", "")


def find_conflicts(schedules: list) -> dict:
    """Классы, которые есть сразу в нескольких расписаниях -> {класс: [ключи расписаний]}."""
    where = {}
    for s in schedules:
        for cls in s["classes"]:
            where.setdefault(cls, []).append(s["key"])
    return {c: keys for c, keys in where.items() if len(keys) > 1}


def _closest(candidates: list, key: str):
    """Среди расписаний выбирает ближайшее по дате к key (если даты не распознаны — первое)."""
    try:
        base = _date.fromisoformat(key)
        return min(candidates, key=lambda s: abs((_date.fromisoformat(s["key"]) - base).days))
    except ValueError:
        return candidates[0]


def merge_schedules(schedules: list, pick: str = None, fallback: dict = None) -> dict:
    """Собирает то, что видят ученики.
    • Класс есть в одном расписании — берём его оттуда (со своей датой).
    • Класс есть в нескольких — берём из расписания pick (ключ выбранной даты).
    • pick не задан (админ ещё не выбрал) — такой класс остаётся как был в fallback (прежнее опубликованное);
      если там его не было — пока не показывается.
    -> {"date", "classes", ["dates"]}"""
    by_class = {}
    for s in schedules:
        for cls in s["classes"]:
            by_class.setdefault(cls, []).append(s)
    classes, dates = {}, {}
    for cls, owners in by_class.items():
        if len(owners) == 1:
            src = owners[0]
        elif pick:
            src = next((s for s in owners if s["key"] == pick), None) or _closest(owners, pick)
        elif fallback and cls in fallback.get("classes", {}):
            classes[cls] = fallback["classes"][cls]
            dates[cls] = class_date(fallback, cls)
            continue
        else:
            continue
        classes[cls] = src["classes"][cls]
        dates[cls] = src["date"]
    if not classes:
        return {"date": "", "classes": {}}
    main = Counter(dates.values()).most_common(1)[0][0]
    out = {"date": main, "classes": classes}
    if len(set(dates.values())) > 1:
        out["dates"] = dates
    return out


def grades_range(classes) -> str:
    """['5а','6б','7а','9а','11а'] -> '5–7, 9, 11'."""
    gs = sorted({grade_of(c) for c in classes if grade_of(c) != 99})
    parts, i = [], 0
    while i < len(gs):
        j = i
        while j + 1 < len(gs) and gs[j + 1] == gs[j] + 1:
            j += 1
        parts.append(str(gs[i]) if i == j else f"{gs[i]}–{gs[j]}")
        i = j + 1
    return ", ".join(parts) or "—"


# ---------- файл от админа ----------
def load_file_schedule(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8-sig"))
    classes = {}
    for name, items in data["classes"].items():
        key = norm_class(name) or name.lower()
        ls = []
        for i, it in enumerate(items, 1):
            if isinstance(it, str):
                ls.append({"n": i, "subject": it, "time": ""})
            else:
                d = {"n": int(it.get("n", i)), "subject": it["subject"], "time": it.get("time", "")}
                if it.get("extra"):
                    d["extra"] = list(it["extra"])
                ls.append(d)
        classes[key] = ls
    if not classes:
        raise ValueError("В файле нет классов")
    return {"date": data.get("date", "Расписание из файла"), "classes": classes}


# ---------- вывод ----------
def class_hash(date: str, lessons: list) -> str:
    return hashlib.md5(json.dumps([date, lessons], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def visible(lessons: list) -> list:
    """Уроки без пустых строк и без «окон» в начале и в конце дня."""
    ls = [dict(l) for l in lessons if l["subject"].strip()]
    while ls and ls[0]["subject"] == "---":
        ls.pop(0)
    while ls and ls[-1]["subject"] == "---":
        ls.pop()
    return ls


def lesson_rows(lessons: list) -> list:
    """-> [(метка, время, предмет)]; метка: номер урока, «•» (без номера) или «➕» (доп. занятие)."""
    rows = []
    for l in visible(lessons):
        subj = WINDOW if l["subject"] == "---" else l["subject"]
        rows.append((str(l["n"]) if l["n"] else "•", l.get("time", ""), subj))
        for e in l.get("extra", []):
            rows.append(("➕", "", e))
    return rows


_KEYCAPS = {str(i): e for i, e in enumerate("1️⃣ 2️⃣ 3️⃣ 4️⃣ 5️⃣ 6️⃣ 7️⃣ 8️⃣ 9️⃣ 🔟".split(), 1)}


def _line(n: str, t: str, s: str) -> str:
    mark = _KEYCAPS.get(n) or (n if n in ("➕", "•") else f"{n}.")
    subj = f"<i>{html_lib.escape(s)}</i>" if s == WINDOW else f"<b>{html_lib.escape(s)}</b>"
    return f"{mark} {subj}" + (f"  <i>{html_lib.escape(t)}</i>" if t else "")


def format_text(cls: str, date: str, lessons: list) -> str:
    rows = lesson_rows(lessons)
    out = [f"📅 <b>{html_lib.escape(date)}</b>", f"🎓 Класс <b>{html_lib.escape(cls)}</b>", ""]
    out += [_line(*r) for r in rows] or ["Занятий нет 🎉"]
    return "\n".join(out)


def format_all(sch: dict, limit: int = 3800) -> list:
    """Расписание всей школы текстом, разбитое на куски под лимит Telegram. Классы с разными датами — отдельными блоками."""
    groups = {}
    for cls in sorted(sch["classes"], key=class_sort_key):
        groups.setdefault(class_date(sch, cls), []).append(cls)
    chunks, cur = [], ""
    for date, names in groups.items():
        head = f"📅 <b>{html_lib.escape(date)}</b>\n"
        if cur and len(cur) + len(head) > limit:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + head
        for cls in names:
            body = "\n".join(_line(*r) for r in lesson_rows(sch["classes"][cls])) or "Занятий нет"
            block = f"\n🎓 <b>{html_lib.escape(cls)}</b>\n{body}\n"
            if len(cur) + len(block) > limit:
                chunks.append(cur)
                cur = ""
            cur += block
    if cur:
        chunks.append(cur)
    return chunks or ["Расписание пока пустое."]


# ==========================================================================
# Картинка с расписанием
# ==========================================================================

SS = 2  # суперсэмплинг: рисуем в 2× и уменьшаем — края получаются гладкими
FOOTER = "Расписание Школы №34"

_FONTS = {
    False: ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "arial.ttf", "segoeui.ttf"),
    True: ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf",
           "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "arialbd.ttf", "segoeuib.ttf"),
}

# цвета по предмету: (насыщенный, бледный для светлой темы)
_SUBJECT_COLORS = {
    "math": ((59, 110, 220), (232, 240, 255)),    # алгебра, геометрия, информатика
    "lang": ((225, 70, 100), (255, 236, 241)),    # русский, литература
    "sci": ((22, 163, 110), (225, 247, 238)),     # физика, химия, биология, география
    "hum": ((217, 138, 20), (255, 243, 222)),     # история, обществознание
    "fl": ((139, 92, 246), (240, 234, 255)),      # иностранные языки
    "pe": ((242, 100, 40), (255, 237, 228)),      # физкультура, технология, ОБЖ
    "other": ((100, 116, 139), (238, 242, 247)),  # всё остальное
}
_SUBJECT_WORDS = [
    ("math", ("алгебр", "геометр", "матем", "информат", "вис", "вероятност")),
    ("lang", ("русск", "литер", "культура речи", "родн")),
    ("sci", ("физик", "хим", "биолог", "географ", "астроном")),
    ("hum", ("истор", "общест", "мхк", "право", "экономик")),
    ("fl", ("ин. яз", "ин.яз", "англ", "немец", "франц", "иностр")),
    ("pe", ("физкульт", "физ-ра", "технолог", "обж")),
]
BRAND = (59, 110, 220)

_THEMES = {
    False: dict(bg=(244, 246, 251), head=((59, 110, 220), (24, 46, 99)), horizontal=False,
                date=(200, 216, 250), foot=(122, 130, 148), ink=(28, 33, 45), halo=.70,
                win_card=(238, 242, 247), win_badge=(203, 210, 224), win_text=(122, 130, 148)),
    True: dict(bg=(13, 18, 33), head=((79, 70, 229), (37, 99, 235)), horizontal=True,
               date=(214, 222, 255), foot=(120, 134, 170), ink=(232, 238, 252), halo=.62,
               win_card=(24, 31, 52), win_badge=(55, 65, 90), win_text=(130, 140, 165)),
}


def subject_kind(subject: str) -> str:
    low = subject.lower()
    for kind, words in _SUBJECT_WORDS:
        if any(re.search(r"(?<!\w)" + re.escape(w), low) for w in words):
            return kind
    return "other"


def live_lesson(lessons: list, bells: list, now_min: int):
    """Какой урок идёт сейчас или будет следующим.
    bells — [(начало, конец)] в минутах от полуночи, по номерам уроков с 1.
    -> (номер урока, 'now' | 'next', минут до конца / до начала) или None, если уроки кончились."""
    nums = sorted({l["n"] for l in visible(lessons) if 1 <= l["n"] <= len(bells)})
    for n in nums:
        start, end = bells[n - 1]
        if start <= now_min < end:
            return n, "now", end - now_min
        if now_min < start:
            return n, "next", start - now_min
    return None


def _fmt_min(m: int) -> str:
    h, mm = divmod(m, 60)
    return f"{h} ч {mm} мин" if h else f"{mm} мин"


@lru_cache(maxsize=None)
def _font(size: int, bold: bool = False):
    for name in _FONTS[bold]:
        try:
            return ImageFont.truetype(name, int(size * SS))
        except OSError:
            continue
    return ImageFont.load_default()


def _px(v) -> int:
    return int(v * SS)


def _mix(c, to, k):  # k=0 -> c, k=1 -> to
    return tuple(round(a + (b - a) * k) for a, b in zip(c, to))


def _gradient(w: int, h: int, top, bottom, horizontal: bool = False) -> Image.Image:
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    n = w if horizontal else h
    for i in range(n):
        k = i / max(1, n - 1)
        fill = tuple(round(a + (b - a) * k) for a, b in zip(top, bottom))
        d.line([(i, 0), (i, h)] if horizontal else [(0, i), (w, i)], fill=fill)
    return img


@lru_cache(maxsize=4)
def _header(dark: bool, w: int, h: int):
    """Градиентная шапка со скруглёнными углами: (картинка, маска). Одинакова у всех карточек темы — считаем один раз."""
    th = _THEMES[dark]
    head = _gradient(w, h, *th["head"], horizontal=th["horizontal"])
    mask = Image.new("L", head.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, head.width - 1, head.height - 1], radius=_px(36), fill=255)
    return head, mask


def render_image(cls: str, date: str, lessons: list, dark: bool = False, live=None, times: dict = None) -> bytes:
    """Карточка расписания класса -> JPEG (bytes).
    dark  — тёмная тема;
    live  — результат live_lesson(): текущий урок заливается цветом, следующий выделяется рамкой;
    times — {номер урока: '8:30–9:15'}: подставляется, если на сайте времени нет."""
    th, times = _THEMES[bool(dark)], times or {}
    rows = [("+" if n == "➕" else n, t or (times.get(int(n), "") if n.isdigit() else ""), s)
            for n, t, s in lesson_rows(lessons)] or [("", "", "Занятий нет")]
    nums = [int(n) for n, _, _ in rows if n.isdigit()]
    first_n = min(nums) if nums else None

    W, PAD, HEAD, ROW, GAP = 1000, 36, 180, 92, 12
    H = PAD + HEAD + 24 + len(rows) * (ROW + GAP) - GAP + 96
    img = Image.new("RGB", (_px(W), _px(H)), th["bg"])

    # шапка
    head, mask = _header(bool(dark), _px(W - 2 * PAD), _px(HEAD))
    img.paste(head, (_px(PAD), _px(PAD)), mask)
    d = ImageDraw.Draw(img)

    def fit(text, font, width):
        if d.textlength(text, font=font) <= width:
            return text
        while text and d.textlength(text + "…", font=font) > width:
            text = text[:-1]
        return text + "…"

    title, size = f"Класс {cls}", 62
    while size > 34 and d.textlength(title, font=_font(size, True)) > _px(W - 2 * PAD - 76):
        size -= 2
    d.text((_px(PAD + 38), _px(PAD + 28)), fit(date, _font(29), _px(W - 2 * PAD - 76)), font=_font(29), fill=th["date"])
    d.text((_px(PAD + 38), _px(PAD + 74 + (62 - size) // 2)), title, font=_font(size, True), fill="white")

    y = PAD + HEAD + 24
    for n, t, s in rows:
        cy, right = y + ROW // 2, W - PAD - 28
        is_window = s == WINDOW
        kind = subject_kind(s)
        accent = _SUBJECT_COLORS[kind][0]
        if dark and kind == "other":
            accent = (96, 130, 200)
        hl = accent if kind != "other" else BRAND   # цвет подсветки: серым «текущий урок» не выделить
        cur = nxt = False
        if live and n == str(live[0]):
            cur, nxt = live[1] == "now", live[1] == "next"

        card = (th["win_card"] if is_window else
                _mix(accent, th["bg"], .84) if dark else _SUBJECT_COLORS[kind][1])
        badge_bg, badge_fg = (th["win_badge"] if is_window else accent), "white"
        text_c = th["win_text"] if is_window else th["ink"]
        time_c = th["win_text"] if is_window else (_mix(accent, (255, 255, 255), .4) if dark else accent)
        sub, sub_c = None, None

        if cur:   # идёт сейчас — заливка
            d.rounded_rectangle([_px(PAD - 6), _px(y - 6), _px(W - PAD + 6), _px(y + ROW + 6)],
                                radius=_px(30), fill=_mix(hl, th["bg"], th["halo"]))
            d.rounded_rectangle([_px(PAD), _px(y), _px(W - PAD), _px(y + ROW)], radius=_px(24), fill=hl)
            badge_bg, badge_fg, text_c, time_c = "white", hl, "white", "white"
            sub, sub_c = f"●  Идёт сейчас · ещё {_fmt_min(live[2])}", "white"
        else:
            outline = (hl, 4) if nxt else ((_mix(accent, th["bg"], .68), 2) if dark and not is_window else (None, 0))
            d.rounded_rectangle([_px(PAD), _px(y), _px(W - PAD), _px(y + ROW)], radius=_px(24), fill=card,
                                outline=outline[0], width=_px(outline[1]))
            if nxt:
                label = "Скоро начало" if int(n) == first_n else "Перемена"
                sub = f"{label} · через {_fmt_min(live[2])}"
                sub_c = _mix(hl, (255, 255, 255), .35) if dark else hl

        # номер
        d.ellipse([_px(PAD + 26), _px(cy - 28), _px(PAD + 82), _px(cy + 28)], fill=badge_bg)
        d.text((_px(PAD + 54), _px(cy)), n or "–", font=_font(30, True), fill=badge_fg, anchor="mm")
        # время справа
        tf = _font(23)
        tw = d.textlength(t, font=tf) if t else 0
        if t:
            d.text((_px(right), _px(cy - (14 if sub else 0))), t, font=tf, fill=time_c, anchor="rm")
        # предмет
        sf = _font(32, not is_window)
        room = _px(right - PAD - 112 - 24) - tw
        d.text((_px(PAD + 112), _px(cy - 15 if sub else cy)), fit(s, sf, room), font=sf, fill=text_c, anchor="lm")
        if sub:
            d.text((_px(PAD + 112), _px(cy + 22)), sub, font=_font(20, True), fill=sub_c, anchor="lm")
        y += ROW + GAP

    d.text((_px(W // 2), _px(H - 44)), FOOTER, font=_font(22), fill=th["foot"], anchor="mm")
    img = img.reduce(SS)  # ровно в SS раз меньше: усреднение блоков (это и есть суперсэмплинг), в разы быстрее LANCZOS
    buf = io.BytesIO()
    # JPEG кодируется в десятки раз быстрее PNG(optimize) и весит меньше; Telegram всё равно пережимает фото в JPEG.
    img.save(buf, "JPEG", quality=92, subsampling=0)
    return buf.getvalue()
