"""Страна/регион найма — доменный Value Object.

Зачем VO, а не `str`: «Anywhere», «Worldwide» и пустая строка — не страны, а отсутствие
ограничения; без нормализации они попадали бы в фасет отдельными бакетами, как когда-то
«Worldwide» против «Remote» у городов. Список стран у вакансии — кортеж: глобальный портал
часто разрешает найм из нескольких стран одновременно.
"""
from dataclasses import dataclass
from typing import Any

#: Единый словарь подписей «места нет»: «Anywhere», «Worldwide», «Remote», «везде» и т.п.
#: Один на домен, потому что подпись работает КЛЮЧОМ сразу в двух фасетах: в стране она
#: означает «страны нет» (`Country.from_label` -> None), в городе — доменную `REMOTE_CITY`.
#: Пока словарь жил копиями (`talanto._NO_PLACE_LABELS`, `getmatch._NO_PLACE_LABELS`,
#: `weworkremotely._ANYWHERE`, inline `jobicy == "anywhere"` + `_NO_COUNTRY`), ярлык попадал
#: в city, но не в country, и одно состояние делилось на бакеты (инцидент 07.08.2026:
#: 11 978 «Remote» против 219 «Worldwide» у городов; замер 08.08.2026 по кешу — «Anywhere in
#: the World» 326, «World» 5, «Весь мир» 43, «Удалённо» 3). Сравнение — по всей подписи после
#: `casefold` и `ё -> е`, поэтому список записан уже свёрнутым (без «ё» и без хвостовой точки).
#: Уточнённые формы («Remote - Europe», «Удалённо по РФ») сюда НЕ входят: там названо
#: ограничение найма, и терять его нельзя.
_NO_PLACE = frozenset({
    "", "anywhere", "anywhere in the world", "worldwide", "world", "global",
    "remote", "remote work",
    "весь мир", "удаленно", "удаленка", "удаленная работа", "везде",
})


def _fold_label(raw: Any) -> str:
    """Подпись к сравнимому виду: пробелы схлопнуты, регистр снят, «ё» -> «е», хвостовая
    точка срезана (в кеше встречается «Весь мир.»)."""
    return " ".join(str(raw or "").split()).casefold().replace("ё", "е").rstrip(" .")


def is_no_place(raw: Any) -> bool:
    """Единственный предикат «подпись означает отсутствие места».

    `Country.from_label` отдаёт по нему None (страны нет), адаптеры источников сводят
    город к `REMOTE_CITY` (города нет). Своя копия списка в адаптере — тот же класс дефекта,
    что дублированные таблицы грейдов и расписаний: правка одного словаря расходится с
    другим молча, и один ярлык начинает значить в city и country разное.
    """
    return _fold_label(raw) in _NO_PLACE


@dataclass(frozen=True, slots=True)
class Country:
    """Название страны/региона найма в том виде, в каком его отдал портал."""

    name: str

    def __str__(self) -> str:
        return self.name

    @classmethod
    def from_label(cls, raw: Any) -> "Country | None":
        """Мягкий парсер внешнего значения: пусто/«Anywhere» -> None (см. `is_no_place`)."""
        value = " ".join(str(raw or "").split())
        if is_no_place(value):
            return None
        return cls(value)

    @classmethod
    def many(cls, values: Any) -> tuple["Country", ...]:
        """Список значений -> кортеж без пустых и повторов (порядок первого вхождения)."""
        if values is None:
            return ()
        if isinstance(values, (str, bytes)):
            values = [values]
        out: list[Country] = []
        seen: set[str] = set()
        for raw in values:
            country = raw if isinstance(raw, Country) else cls.from_label(raw)
            if country is None:
                continue
            key = country.name.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(country)
        return tuple(out)
