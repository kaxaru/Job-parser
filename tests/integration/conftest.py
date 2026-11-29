"""Интеграционные тесты корневого продукта: маркер по МЕСТУ, а не по памяти.

Все тесты каталога получают `pytest.mark.integration` автоматически: забыть `pytestmark`
в новом файле нельзя, и обычный `pytest` (addopts `-m "not integration"`) их не запустит.
Импортировать `hrwork` здесь запрещено — корневой `pytest_configure` обязан успеть
подложить fallback-профиль ДО импорта `hrwork.config`.
"""
from pathlib import Path

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Помечаем ТОЛЬКО этот каталог: хук conftest видит items всей сессии."""
    root = Path(__file__).resolve().parent
    for item in items:
        path = getattr(item, "path", None)
        if path is not None and Path(path).resolve().is_relative_to(root):
            item.add_marker(pytest.mark.integration)
