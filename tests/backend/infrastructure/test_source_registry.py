"""Реестр источников: каждое имя из `config.SOURCES` реально зарегистрировано.

Инцидент-класс: регистрация — side-effect импорта в `sources/__init__.py`. Забытая строка
`from . import <модуль>` даёт `get_source(name) is None`, и сбор молча пропускает портал с
одним WARNING. Страж сверяет ВЕСЬ набор из `SOURCES`, а не два-три имени, которые помнят
отдельные тесты.
"""
import pytest

from hrwork.config import SOURCES
from hrwork.infrastructure.sources import get_source


@pytest.mark.parametrize("name", SOURCES)
def test_every_configured_source_is_registered(name):
    source = get_source(name)
    assert source is not None
    assert source.name == name
