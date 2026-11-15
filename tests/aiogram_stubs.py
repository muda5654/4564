"""Лёгкие заглушки aiogram/aiohttp — нужны ТОЛЬКО для тестов в среде, где эти пакеты не установлены.
Если aiogram установлен, install() ничего не делает и тесты идут на настоящей библиотеке."""
import sys
import types


class _Magic:
    """Всё, что угодно: атрибут, вызов, оператор. Вызов с одной функцией работает как декоратор."""
    def __getattr__(self, name):
        return _Magic()

    def __call__(self, *a, **k):
        if len(a) == 1 and not k and callable(a[0]) and not isinstance(a[0], _Magic):
            return a[0]
        return _Magic()

    def __eq__(self, other):
        return _Magic()

    def __hash__(self):
        return id(self)

    __invert__ = __and__ = __or__ = lambda self, *a: _Magic()


class _Module(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Magic()


class _Kb:
    def __init__(self):
        self.buttons, self.sizes = [], ()

    def button(self, text, callback_data=None, **kw):
        self.buttons.append((text, callback_data))

    def adjust(self, *sizes):
        self.sizes = sizes

    def as_markup(self, **kw):
        return self.build()


class InlineKeyboardBuilder(_Kb):
    def build(self):
        return {"buttons": self.buttons, "sizes": self.sizes}


class ReplyKeyboardMarkup:
    def __init__(self, buttons=(), sizes=()):
        self.buttons, self.sizes = list(buttons), sizes


class ReplyKeyboardBuilder(_Kb):
    def build(self):
        return ReplyKeyboardMarkup([t for t, _ in self.buttons], self.sizes)


class BufferedInputFile:
    def __init__(self, data, filename):
        self.data, self.filename = data, filename


class TelegramBadRequest(Exception):
    def __init__(self, method=None, message=""):  # как у настоящего: TelegramBadRequest(method, message)
        super().__init__(message)
        self.message = message


class TelegramForbiddenError(Exception):
    def __init__(self, method=None, message=""):
        super().__init__(message)
        self.message = message


class TelegramMigrateToChat(Exception):
    def __init__(self, method=None, message="", migrate_to_chat_id=0):
        super().__init__(message)
        self.migrate_to_chat_id = migrate_to_chat_id


class TelegramRetryAfter(Exception):
    retry_after = 1


class BaseMiddleware:
    pass


class Router:
    def __init__(self, name=None):
        self.message = self.callback_query = self.errors = self.inline_query = self.my_chat_member = _Magic()


class CallbackQuery:
    pass


class Message:
    pass


class ErrorEvent:
    pass


def install():
    try:
        import aiogram  # noqa: F401
        import aiohttp  # noqa: F401
        return False
    except ImportError:
        pass
    def mod(name, **attrs):
        m = _Module(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m
    mod("aiogram", BaseMiddleware=BaseMiddleware, Router=Router, F=_Magic(), Bot=object, Dispatcher=object)
    mod("aiogram.exceptions", TelegramBadRequest=TelegramBadRequest, TelegramRetryAfter=TelegramRetryAfter,
        TelegramForbiddenError=TelegramForbiddenError, TelegramMigrateToChat=TelegramMigrateToChat)
    mod("aiogram.filters", Command=_Magic(), CommandStart=_Magic())
    mod("aiogram.types", BufferedInputFile=BufferedInputFile, CallbackQuery=CallbackQuery, Message=Message,
        ReplyKeyboardMarkup=ReplyKeyboardMarkup, ErrorEvent=ErrorEvent)
    mod("aiogram.utils")
    mod("aiogram.utils.keyboard", InlineKeyboardBuilder=InlineKeyboardBuilder, ReplyKeyboardBuilder=ReplyKeyboardBuilder)
    mod("aiohttp", ClientSession=object, ClientTimeout=object, web=_Magic())
    return True
