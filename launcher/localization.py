"""Desktop message catalogs shared with the panel and native launcher."""
import json
from dataclasses import dataclass
from functools import reduce
from pathlib import Path


DEFAULT_LOCALE = "zh-CN"
LOCALES = (DEFAULT_LOCALE, "en-US")
_DIRECTORY = Path(__file__).with_name("locales")
_CATALOGS = {
    locale: json.loads((_DIRECTORY / f"{locale}.json").read_text(encoding="utf-8"))
    for locale in LOCALES
}


def normalize_locale(locale):
    return locale if isinstance(locale, str) and locale in LOCALES else DEFAULT_LOCALE


@dataclass(frozen=True)
class Message:
    """Keep a message translatable while it lives in a cached result or exception."""

    key: str
    args: tuple

    def render(self, locale):
        template = _CATALOGS[normalize_locale(locale)].get(self.key, _CATALOGS[DEFAULT_LOCALE][self.key])
        return template.format(*(render(value, locale) for value in self.args))

    def __str__(self):
        return self.render(DEFAULT_LOCALE)


def message(key, *args):
    return Message(key, args)


def join_messages(parts, key="common.join"):
    parts = iter(parts)
    return reduce(lambda left, right: message(key, left, right), parts, next(parts, ""))


def render(value, locale):
    if isinstance(value, Message):
        return value.render(locale)
    return value


def json_message(value, locale):
    if isinstance(value, Message):
        return value.render(locale)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def error_message(error):
    if len(error.args) == 1 and isinstance(error.args[0], Message):
        return error.args[0]
    return str(error)


def read_locale(data):
    try:
        settings = json.loads((data / "logs" / "settings.json").read_text(encoding="utf-8"))
        return normalize_locale(settings.get("locale")) if isinstance(settings, dict) else DEFAULT_LOCALE
    except (OSError, ValueError):
        return DEFAULT_LOCALE
