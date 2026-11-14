"""Хранилище на SQLite: пользователи, их классы, статистика и настройки бота
переживают перезапуск. Только стандартная библиотека, ничего ставить не нужно."""
import json
import os
import sqlite3
import threading
from pathlib import Path

DB_PATH = os.getenv("DB_PATH") or str(Path(__file__).with_name("bot.db"))
SQLITE_MAGIC = b"SQLite format 3\x00"
_lock = threading.Lock()
_conn = None


def init():
    global _conn
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)  # autocommit
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA synchronous=NORMAL")
    _conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        cls     TEXT,      -- выбранный класс
        seen    TEXT,      -- хэш расписания, которое пользователь уже получил
        first   REAL,      -- первое обращение (NULL у админа)
        last    REAL       -- последнее обращение (NULL у админа)
    );
    CREATE TABLE IF NOT EXISTS stats (name TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    _migrate()


def _migrate():
    """Добавляет колонки, которых нет в базах, созданных старыми версиями."""
    cols = {r[1] for r in _conn.execute("PRAGMA table_info(users)")}
    if "notify" not in cols:
        _conn.execute("ALTER TABLE users ADD COLUMN notify INTEGER NOT NULL DEFAULT 1")      # уведомления об изменениях
    if "notify_img" not in cols:
        _conn.execute("ALTER TABLE users ADD COLUMN notify_img INTEGER NOT NULL DEFAULT 0")  # присылать картинкой
    if "username" not in cols:
        _conn.execute("ALTER TABLE users ADD COLUMN username TEXT")                          # @username (без @)
    if "name" not in cols:
        _conn.execute("ALTER TABLE users ADD COLUMN name TEXT")                              # имя в Telegram
    if "theme" not in cols:
        _conn.execute("ALTER TABLE users ADD COLUMN theme INTEGER NOT NULL DEFAULT 0")       # тема картинки: 0 светлая, 1 тёмная


def changes() -> int:
    """Сколько изменений сделано в базе с момента запуска (растёт при любой записи)."""
    return _conn.total_changes


def _run(sql, args=()):
    with _lock:
        _conn.execute(sql, args)


# ---------- пользователи ----------
def load_users():
    """-> (users {id: класс}, seen {id: хэш}, known {id: {first, last, username, name}}, prefs {id: {notify, notify_img, theme}})"""
    users, seen, known, prefs = {}, {}, {}, {}
    with _lock:
        rows = _conn.execute(
            "SELECT user_id, cls, seen, first, last, notify, notify_img, username, name, theme FROM users").fetchall()
    for uid, cls, sn, first, last, notify, notify_img, username, name, theme in rows:
        prefs[uid] = {"notify": notify, "notify_img": notify_img, "theme": theme}
        if cls:
            users[uid] = cls
        if sn:
            seen[uid] = sn
        if first is not None:
            known[uid] = {"first": first, "last": last if last is not None else first,
                          "username": username or "", "name": name or ""}
    return users, seen, known, prefs


def save_class(uid, cls):
    _run("INSERT INTO users(user_id, cls) VALUES(?, ?) "
         "ON CONFLICT(user_id) DO UPDATE SET cls=excluded.cls", (uid, cls))


def save_seen(uid, h):
    _run("INSERT INTO users(user_id, seen) VALUES(?, ?) "
         "ON CONFLICT(user_id) DO UPDATE SET seen=excluded.seen", (uid, h))


def save_known(uid, first, last, username="", name=""):
    _run("INSERT INTO users(user_id, first, last, username, name) VALUES(?, ?, ?, ?, ?) "
         "ON CONFLICT(user_id) DO UPDATE SET first=COALESCE(users.first, excluded.first), "
         "last=excluded.last, username=excluded.username, name=excluded.name",
         (uid, first, last, username or "", name or ""))


def save_pref(uid, key, value):
    if key not in ("notify", "notify_img", "theme"):
        raise ValueError(key)
    _run(f"INSERT INTO users(user_id, {key}) VALUES(?, ?) "
         f"ON CONFLICT(user_id) DO UPDATE SET {key}=excluded.{key}", (uid, int(value)))


# ---------- статистика ----------
def load_stats() -> dict:
    with _lock:
        return dict(_conn.execute("SELECT name, value FROM stats").fetchall())


def inc_stat(name, n=1):
    _run("INSERT INTO stats(name, value) VALUES(?, ?) "
         "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value", (name, n))


# ---------- настройки (режим, тех. работы, расписания) ----------
def kv_get(key, default=None):
    with _lock:
        row = _conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def kv_set(key, value):
    if value is None:
        _run("DELETE FROM kv WHERE key=?", (key,))
    else:
        _run("INSERT INTO kv(key, value) VALUES(?, ?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value, ensure_ascii=False)))


def kv_items(prefix):
    """Все записи kv, ключ которых начинается с prefix -> [(key, value)]."""
    with _lock:
        rows = _conn.execute("SELECT key, value FROM kv WHERE substr(key, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall()
    return [(k, json.loads(v)) for k, v in rows]


# ---------- выгрузка / загрузка всей базы ----------
def export_to(path):
    """Консистентная копия живой базы в один файл (без -wal/-shm).
    Копируем через отдельное соединение, а не под общим _lock: в режиме WAL чтение не мешает записи, поэтому бот
    не замирает на время копирования (раньше любая запись в БД ждала, пока скопируется вся база)."""
    src = sqlite3.connect(DB_PATH, timeout=30)
    try:
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def check_file(path):
    """Проверяет, что файл — целая база этого бота. Иначе ValueError с понятным текстом."""
    with open(path, "rb") as f:
        if f.read(16) != SQLITE_MAGIC:
            raise ValueError("Это не файл базы SQLite (.db)")
    c = sqlite3.connect(path)
    try:
        try:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("База повреждена (integrity_check)")
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError as e:
            raise ValueError(f"Файл повреждён: {e}")
    finally:
        c.close()
    if "users" not in tables:
        raise ValueError("В файле нет таблицы users — это не база бота")
    return tables


def import_from(path):
    """Заменяет содержимое живой базы содержимым файла path. Всё в одной транзакции:
    при любой ошибке текущая база остаётся нетронутой. Работает и с базами старых версий
    (недостающие колонки получают значения по умолчанию). -> {таблица: строк загружено}"""
    tables = check_file(path)
    copied = {}
    with _lock:
        _conn.execute("ATTACH DATABASE ? AS imp", (path,))
        try:
            _conn.execute("BEGIN IMMEDIATE")
            try:
                for t in ("users", "stats", "kv"):
                    if t not in tables:
                        continue
                    theirs = {r[1] for r in _conn.execute(f"PRAGMA imp.table_info({t})")}
                    mine = [r[1] for r in _conn.execute(f"PRAGMA main.table_info({t})")]
                    common = [c for c in mine if c in theirs]
                    if not common or mine[0] not in common:
                        raise ValueError(f"Таблица {t} в файле имеет неподходящую структуру")
                    cols = ", ".join(common)
                    _conn.execute(f"DELETE FROM main.{t}")
                    _conn.execute(f"INSERT INTO main.{t}({cols}) SELECT {cols} FROM imp.{t}")
                    copied[t] = _conn.execute(f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]
                _conn.execute("COMMIT")
            except BaseException:
                _conn.execute("ROLLBACK")
                raise
        finally:
            _conn.execute("DETACH DATABASE imp")
    return copied
