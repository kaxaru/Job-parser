"""Страна/регион найма — доменный Value Object.

Зачем VO, а не `str`: «Anywhere», «Worldwide» и пустая строка — не страны, а отсутствие
ограничения; без нормализации они попадали бы в фасет отдельными бакетами, как когда-то
«Worldwide» против «Remote» у городов. Список стран у вакансии — кортеж: глобальный портал
часто разрешает найм из нескольких стран одновременно.
"""
from dataclasses import dataclass
from typing import Any

# Слова, которыми порталы обозначают «страны нет / нанимаем везде». Это не страна и не
# должно попадать в фильтр: отдельный пункт «Не указано» собирает и их, и пустое поле.
_NO_COUNTRY = frozenset({
    "", "anywhere", "anywhere in the world", "worldwide", "global", "remote",
    "весь мир", "весь мир.", "удалённо", "везде",
})


@dataclass(frozen=True, slots=True)
class Country:
    """Название страны/региона найма в том виде, в каком его отдал портал."""

    name: str

    def __str__(self) -> str:
        return self.name

    @classmethod
    def from_label(cls, raw: Any) -> "Country | None":
        """Мягкий парсер внешнего значения: пусто/«Anywhere» -> None."""
        value = " ".join(str(raw or "").split())
        if value.casefold() in _NO_COUNTRY:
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
