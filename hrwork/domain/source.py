"""Имя портала-источника (`SourceName`) — Literal на границе config↔domain.

P2.15: `Vacancy.source` был голым `str`, и `candidates.py`/`dry_pool.py` сравнивали его с
литералом `"hh"`. Опечатка в адаптере (`"hhh"`) молча уводила портал из автоотклика:
запись выглядела обычной, а причина «не HH» нигде не называлась. Literal даёт один словарь
имён и статическую проверку там, где значение записано литералом в типизированном коде.

Почему Literal, а не Enum: `source` уезжает в JSON-кеш (`_source`) и в JS-ленту обычной
строкой, адаптеры передают её как `str`, дефолт датакласса — литерал. Enum сменил бы
runtime-тип (json/f-strings/SQL-параметры) и потребовал бы тотального рефакторинга
адаптеров — ровно того, чего P2.15 избегает. Literal — тот же `str` в рантайме.

Набор порталов ПРИ ЭТОМ ОТКРЫТ: `config.SOURCES` — пользовательская настройка, новый
адаптер регистрируется именем, и домен не вправе отвергнуть имя, которого не знает
(`collect.py` сводит записи с `SOURCES` по имени — закрытый белый список разъехался бы с
конфигом). Literal перечисляет известные имена и ловит опечатки статически; runtime-парсер
(`parse_source_name`) сохраняет незнакомую строку как есть.
"""
from typing import Literal, cast

#: Известные порталы — контракт с `config.SOURCES` (порядок канонический, как в config:
#: им дедуп выбирает владельца вакансии). `unknown` — служебное имя для БИТОГО persisted
#: `_source` (не строка), а не портал.
SourceName = Literal[
    'hh', 'hirify', 'talanto', 'getmatch', 'arbeitnow', 'himalayas', 'web3', 'jobicy',
    'greenhouse', 'ashby', 'devitjobs', 'habr', 'djinni', 'weworkremotely', 'lever',
    'smartrecruiters',
    'unknown',
]

#: Настроенные по умолчанию порталы (без служебного `unknown`) — сверяются с config.SOURCES.
SOURCE_NAMES: tuple[SourceName, ...] = (
    'hh', 'hirify', 'talanto', 'getmatch', 'arbeitnow', 'himalayas', 'web3', 'jobicy',
    'greenhouse', 'ashby', 'devitjobs', 'habr', 'djinni', 'weworkremotely', 'lever',
    'smartrecruiters',
)

#: Основной портал: с него работает автоотклик (`candidates.py::_reject_reason`). Имя вместо
#: литерала `"hh"` в сравнениях: опечатка в константе ловится mypy, а не тишиной в пуле.
HH_SOURCE: SourceName = 'hh'

#: Фолбэк для persisted `_source`, который вообще не строка (битый JSON).
UNKNOWN_SOURCE: SourceName = 'unknown'


def parse_source_name(value: object) -> SourceName:
    """Мягкий парсер persisted `_source`: SourceName с безопасным фолбэком, без raise.

    - `None`/`""` -> `HH_SOURCE`: поле `_source` появилось вместе с мульти-портальным
      сбором, поэтому кеш до него — целиком HH (`parse_vacancy` исторически делал
      `raw.get('_source') or 'hh'`; поведение сохраняется);
    - строка -> как есть: набор порталов открыт (config.SOURCES настраивается, новый
      адаптер регистрирует своё имя), поэтому отвергать незнакомую строку нельзя — это
      сломало бы свёртку `collect.py` с `SOURCES`. Литерал ловит опечатку в типизированном
      коде, а незнакомая строка остаётся читаемой и видимой отдельным бакетом срезов;
    - ЛЮБОЕ непустое не-строковое значение (`0`, `false`, `[]`, `{}`, число) ->
      `UNKNOWN_SOURCE`. Проверка «пусто» через truthiness выдавала такие значения за HH:
      `_source: 0` и `_source: false` попадали в автоотклик как hh-вакансии (он необратим),
      хотя это битый JSON, а не портал. Пустая строка — исторический кеш без поля, её
      по-прежнему читаем как HH.
    """
    if value is None or value == "":
        return HH_SOURCE
    if isinstance(value, str):
        return cast(SourceName, value)
    return UNKNOWN_SOURCE
