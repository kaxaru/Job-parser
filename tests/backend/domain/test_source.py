"""`SourceName`: Literal имён порталов, страж дрейфа с config и мягкий парсер persisted `_source`.

P2.15: имя источника приходило голым `str`, и опечатка (в адаптере или в старом кеше) либо
молча убирала портал из автоотклика, либо выдавала чужую запись за HH. Literal перечисляет
известные имена для статической проверки, но runtime-набор остаётся ОТКРЫТЫМ: config.SOURCES
настраивается, и домен не вправе отвергнуть имя, которого не знает.
"""
import json

import pytest

from hrwork.config import PORTAL_SITES, SOURCES
from hrwork.domain.source import (
    HH_SOURCE,
    SOURCE_NAMES,
    UNKNOWN_SOURCE,
    parse_source_name,
)


# ── Страж дрейфа config ↔ domain (как test_role у ROLE_PATTERNS) ────────────────────────
def test_source_names_cover_every_configured_portal():
    assert sorted(SOURCE_NAMES) == sorted(SOURCES)


def test_source_names_match_portal_labels():
    # PORTAL_SITES — подписи ровно настроенных порталов. Новый источник без Literal-члена
    # и без подписи разъедется здесь, а не тихим бакетом в срезах по источникам.
    assert sorted(SOURCE_NAMES) == sorted(PORTAL_SITES)


def test_unknown_is_a_service_name_not_a_portal():
    assert UNKNOWN_SOURCE == "unknown"
    assert UNKNOWN_SOURCE not in SOURCE_NAMES


# ── Мягкий парсер внешнего имени: строка-как-есть или именованный фолбэк ────────────────
@pytest.mark.parametrize("value,expected", [
    ("hh", "hh"),
    ("hirify", "hirify"),
    ("smartrecruiters", "smartrecruiters"),
    ("unknown", "unknown"),
    ("", "hh"),                  # поле _source появилось позже кеша HH -> исторический дефолт
    (None, "hh"),                # ключа нет в записи — то же самое
    ("linkedin", "linkedin"),    # портал вне SOURCE_NAMES: набор открыт, имя не теряется
    ("hirifyy", "hirifyy"),      # опечатка не выдаёт себя за HH и видна отдельным бакетом
    ("HH", "HH"),                # регистр сохраняется: имена порталов точные
    (123, "unknown"),            # битый JSON вместо строки не роняет загрузку кеша
    # P1.5: пустое по truthiness, но НЕ строка — это битый JSON, а не «поля нет».
    # Выдать его за HH значило бы пустить запись в необратимый автоотклик.
    (0, "unknown"),
    (False, "unknown"),
    ([], "unknown"),
    ({}, "unknown"),
])
def test_parse_source_name(value, expected):
    assert parse_source_name(value) == expected


def test_source_name_serializes_as_a_plain_json_string():
    # Literal, а не Enum: формат `_source` в кеше и поля ленты не меняется.
    assert json.dumps(parse_source_name("hirify")) == '"hirify"'
    assert json.dumps({"source": HH_SOURCE}) == '{"source": "hh"}'
