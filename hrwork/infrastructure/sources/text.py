"""Текстовые и типовые утилиты адаптеров источников.

Отдельный модуль, а не приватная функция внутри `hh.py`: тот же стриппер нужен getmatch,
и импорт `hh._strip_html` соседним адаптером связал бы два источника друг с другом ради
одной регулярки (так уже вышло с `BROWSER_UA`).
"""
import re
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

from hrwork.domain.freshness import parse_dt

_TAG_RE = re.compile(r"<[^>]+>")

#: Сколько символов описания кладём в `VacancyRecord.requirement` — подпись карточки в
#: ленте. Не настройка среды: это формат представления, одинаковый у всех источников.
SNIPPET_MAX = 600


def strip_html(s: str) -> str:
    """HTML описания -> плоский текст: теги в пробелы, пробелы схлопнуты.

    Теги заменяются ПРОБЕЛОМ, а не пустой строкой: `<li>Python</li><li>Go</li>` иначе дал бы
    склейку `PythonGo`, и ни один паттерн стека или формы оформления её бы не нашёл."""
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", s)).strip()


def _iso_utc(value: Any) -> str | None:
    """Метка времени портала -> ISO-UTC; мусор -> None.

    Разбор — доменный `freshness.parse_dt`: он уже понимает и unix-секунды, и ISO с «Z», и
    наивную метку (додумывает UTC). Поэтому пять адаптерных копий `_iso` были не пятью
    правилами, а одним — с РАЗНОЙ шириной `except` (у unix-копий `OSError`, у ISO-копий
    только `ValueError`): наивная метка у одной копии оставалась без таймзоны, а у другой
    получала UTC. Ширина `except` теперь одна — доменная.
    """
    dt = parse_dt(value)
    return dt.isoformat() if dt is not None else None


def ts_to_iso(ts: Any) -> str | None:
    """Unix-секунды портала -> ISO-UTC (arbeitnow, himalayas, web3.career)."""
    return _iso_utc(ts)


#: 1000 миллисекунд в секунде. Именованная константа, чтобы в адаптере не появлялось
#: «магическое 1000» и не путались единицы измерения.
MILLISECONDS_PER_SECOND = 1000


def unix_ms_to_iso(raw: Any) -> str | None:
    """Unix-МИЛЛИСЕКУНДЫ портала -> ISO-UTC (Lever `createdAt`).

    Доменный `parse_dt` трактует число как секунды; 1.7e12 секунд — это далёкое будущее
    или OverflowError, а не дата вакансии. Поэтому единицы переводятся здесь явно, до
    вызова общего парсера. Ноль/мусор -> None, как у остальных парсеров внешних данных.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return _iso_utc(value / MILLISECONDS_PER_SECOND)


def iso_to_iso(raw: Any) -> str | None:
    """ISO-строка портала -> ISO-UTC (jobicy)."""
    return _iso_utc(raw)


def rfc822_to_iso(raw: Any) -> str | None:
    """RFC 822 дата RSS (`Sun, 29 Nov 2026 14:20:51 +0000`) -> ISO-UTC (WWR, Djinni).

    Доменный `parse_dt` знает только ISO и unix-секунды: `datetime.fromisoformat` на этой
    строке бросает ValueError, и без отдельного разбора дата публикации у RSS-источников
    молча становилась бы None (вакансия уезжала бы в UNKNOWN-свежесть). Наивную метку
    трактуем как UTC — контракт тот же, что у `parse_dt`.
    """
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()
