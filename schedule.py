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

_FONTS = {
    False: ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "arial.ttf", "segoeui.ttf"),
    True: ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf",
           "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "arialbd.ttf", "segoeuib.ttf"),
}

# палитра
NAVY, BLUE, SKY = (24, 46, 99), (59, 110, 220), (232, 240, 255)
INK, GREY, LINE = (28, 33, 45), (122, 130, 148), (226, 232, 243)
BG, CARD = (243, 246, 252), (255, 255, 255)


@lru_cache(maxsize=None)
def _font(size: int, bold: bool = False):
    for name in _FONTS[bold]:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _gradient(w: int, h: int, top, bottom) -> Image.Image:
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        k = y / max(1, h - 1)
        d.line([(0, y), (w, y)], fill=tuple(round(a + (b - a) * k) for a, b in zip(top, bottom)))
    return img


def render_image(cls: str, date: str, lessons: list) -> bytes:
    """Карточка расписания класса -> PNG (bytes)."""
    rows = [("+" if n == "➕" else n, t, s) for n, t, s in lesson_rows(lessons)] or [("", "", "Занятий нет")]
    W, PAD, HEAD, ROW, GAP = 1000, 36, 190, 86, 12
    H = PAD + HEAD + 24 + len(rows) * (ROW + GAP) - GAP + PAD + 44
    img = Image.new("RGB", (W, H), BG)

    # шапка с градиентом и скруглением
    head = _gradient(W - 2 * PAD, HEAD, BLUE, NAVY)
    mask = Image.new("L", head.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, head.width - 1, head.height - 1], radius=36, fill=255)
    img.paste(head, (PAD, PAD), mask)
    d = ImageDraw.Draw(img)
    d.text((PAD + 36, PAD + 30), date, font=_font(30), fill=(200, 216, 250))
    d.text((PAD + 36, PAD + 78), f"Класс {cls}", font=_font(62, True), fill="white")

    def fit(text, font, width):
        if d.textlength(text, font=font) <= width:
            return text
        while text and d.textlength(text + "…", font=font) > width:
            text = text[:-1]
        return text + "…"

    y = PAD + HEAD + 24
    for n, t, s in rows:
        is_window = s == WINDOW
        d.rounded_rectangle([PAD, y, W - PAD, y + ROW], radius=24, fill=CARD, outline=LINE, width=2)
        # бейдж с номером
        cx, cy, r = PAD + 54, y + ROW // 2, 28
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=LINE if is_window else (BLUE if n not in ("+", "•") else SKY))
        nf = _font(30, True)
        d.text((cx, cy), n or "–", font=nf, fill=GREY if is_window else ("white" if n not in ("+", "•") else BLUE), anchor="mm")
        # время справа
        right = W - PAD - 28
        if t:
            tf = _font(24)
            tw = d.textlength(t, font=tf)
            d.rounded_rectangle([right - tw - 28, cy - 22, right, cy + 22], radius=22, fill=SKY)
            d.text((right - 14, cy), t, font=tf, fill=BLUE, anchor="rm")
            right -= tw + 28 + 20
        # предмет
        sf = _font(32, not is_window)
        d.text((PAD + 112, cy), fit(s, sf, right - (PAD + 112)), font=sf, fill=GREY if is_window else INK, anchor="lm")
        y += ROW + GAP

    d.text((W // 2, H - PAD - 6), "Школьный бот №34", font=_font(22), fill=GREY, anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
