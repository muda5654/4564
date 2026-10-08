"""Парсинг расписания с сайта школы, загрузка из файла, форматирование и картинка."""
import hashlib
import html as html_lib
import io
import json
import re
from functools import lru_cache
from datetime import date as _date

from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont

CLASS_RE = re.compile(r"^(\d{1,2})\s*([а-яёa-z])(?:\s+(.+))?$", re.I)
LAT2CYR = str.maketrans("abcekmhopxyABCEKMHOPXY", "авсекмнорхуАВСЕКМНОРХУ")


def norm_class(text: str):
    """'5 а' / '5a' / '11а гуманитарный профиль' -> '5а' / '11а гуманитарный профиль'. Не класс -> None."""
    t = " ".join(text.split()).translate(LAT2CYR).lower()
    m = CLASS_RE.match(t)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)}" + (f" {m.group(3)}" if m.group(3) else "")


_MONTHS = [("янв", 1), ("фев", 2), ("мар", 3), ("апр", 4), ("мая", 5), ("май", 5), ("июн", 6),
           ("июл", 7), ("авг", 8), ("сен", 9), ("окт", 10), ("ноя", 11), ("дек", 12)]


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
    cands = [year] if year else [ref.year - 1, ref.year, ref.year + 1]
    best = None
    for y in cands:
        try:
            d = _date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    return best


def grade_of(cls: str) -> int:
    m = re.match(r"\d+", cls)
    return int(m.group()) if m else 99


# ---------- парсинг сайта ----------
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


def parse_site(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    m = re.search(r"Расписание уроков на [^\n]+", soup.get_text("\n"))
    date = m.group(0).strip() if m else "Расписание уроков"
    classes = {}
    for table in soup.find_all("table"):
        groups = []  # (колонка номера урока, класс, колонка времени)
        for row in table_to_grid(table):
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
    if not classes:
        raise ValueError("На странице не найдено ни одного класса")
    return {"date": date, "classes": classes}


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
    ls = [dict(l) for l in lessons if l["subject"].strip()]
    while ls and ls[0]["subject"] == "---":
        ls.pop(0)
    while ls and ls[-1]["subject"] == "---":
        ls.pop()
    return ls


def _rows(lessons):
    rows = []
    for l in visible(lessons):
        subj = "— (окно)" if l["subject"] == "---" else l["subject"]
        rows.append((str(l["n"]) if l["n"] else "•", l.get("time", ""), subj))
        for e in l.get("extra", []):
            rows.append(("➕", "", e))
    return rows


def _line(n, t, s):
    mark = n if n in ("➕", "•") else f"{n}."
    return f"{mark} {'<i>(' + html_lib.escape(t) + ')</i> ' if t else ''}{html_lib.escape(s)}"


def format_text(cls: str, date: str, lessons: list) -> str:
    rows = _rows(lessons)
    out = [f"📅 <b>{html_lib.escape(date)}</b>", f"🎓 <b>{html_lib.escape(cls)}</b>", ""]
    if not rows:
        out.append("Занятий нет 🎉")
    out += [_line(*r) for r in rows]
    return "\n".join(out)


def format_all(date: str, classes: dict, limit: int = 3800) -> list:
    """Расписание всей школы текстом, разбитое на куски под лимит Telegram."""
    chunks, cur = [], f"📅 <b>{html_lib.escape(date)}</b>\n"
    for cls in sorted(classes, key=lambda c: (grade_of(c), c)):
        rows = _rows(classes[cls])
        body = "\n".join(_line(*r) for r in rows) or "Занятий нет"
        block = f"\n🎓 <b>{html_lib.escape(cls)}</b>\n{body}\n"
        if len(cur) + len(block) > limit:
            chunks.append(cur)
            cur = ""
        cur += block
    chunks.append(cur)
    return chunks


@lru_cache(maxsize=None)
def _font(size):
    for name in ("DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_image(cls: str, date: str, lessons: list) -> bytes:
    """Картинка-«скрин» столбца класса."""
    rows = [("+" if n == "➕" else n, t, s) for n, t, s in _rows(lessons)] or [("", "", "Занятий нет")]
    W, row_h, head_h = 900, 64, 130
    H = head_h + row_h * len(rows) + 20
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, head_h - 10], fill="#2b5797")
    d.text((24, 18), date, font=_font(26), fill="white")
    d.text((24, 60), f"Класс {cls}", font=_font(36), fill="white")
    f = _font(28)

    def fit(text, font, width):
        """Обрезает текст с «…», чтобы он влез в картинку."""
        if d.textlength(text, font=font) <= width:
            return text
        while text and d.textlength(text + "…", font=font) > width:
            text = text[:-1]
        return text + "…"

    for i, (n, t, s) in enumerate(rows):
        y = head_h + i * row_h
        d.rectangle([0, y, W, y + row_h], fill="#f1f5fb" if i % 2 == 0 else "white")
        d.text((24, y + 16), n, font=f, fill="#2b5797")
        d.text((80, y + 16), t, font=_font(22), fill="#777777")
        d.text((200, y + 16), fit(s, f, W - 200 - 20), font=f, fill="#111111")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
