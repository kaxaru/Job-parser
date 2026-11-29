"""Отчёт последнего прогона сбора — `data/collect_run.json`.

Зачем отдельный файл, а не строка в логе. Сбор умеет отказывать (кеш свежий, ни один
источник не ответил, источник просел) — и до 29.11.2026 об этом знал только лог: лента,
дашборд и человек видели замороженный кеш без объяснения причины. Отчёт переживает
перезапуски и читается presentation-слоем как единственный ответ на «что случилось
с последним сбором».

Контракт схемы (`SCHEMA_VERSION`) — в `hrwork/application/collect.py::CollectReport.to_dict`;
этот модуль владеет только путём файла и атомарной записью/мягким чтением.
"""
from __future__ import annotations

from typing import Any

from hrwork.config import DATA_DIR

from .jsonio import atomic_write_json, read_json_or

#: Версия схемы отчёта. Файл на диске переживает апдейты, поэтому потребитель обязан
#: отличать «поле есть» от «поле из другой версии схемы», а не угадывать по наличию ключей.
SCHEMA_VERSION = 1

COLLECT_RUN_FILE = DATA_DIR / 'collect_run.json'


def save_collect_run(report: dict[str, Any]) -> None:
    """Атомарно записать отчёт прогона (схема — `CollectReport.to_dict`).

    Атомарность обязательна: отчёт читают лента и дашборд ПАРАЛЛЕЛЬНО со сбором, и
    полузаписанный JSON означал бы «неизвестный статус» вместо прошлого честного."""
    atomic_write_json(COLLECT_RUN_FILE, report, indent=2)


def load_collect_run() -> dict[str, Any]:
    """Отчёт прошлого прогона или `{}` (файла нет / битый / не объект) — мягкий контракт.

    Вызывающий — гейт сбора (`collect.py::_prior_by_source`): отсутствие отчёта означает
    только «базы сравнения отсюда нет», и гейт уходит на фолбэк
    `cache_meta.json::pre_dedup_by_source`. Падать нельзя: файл мог быть написан прошлой
    версией или поправлен руками — это не повод отменять сбор."""
    data: Any = read_json_or(COLLECT_RUN_FILE, {})
    return data if isinstance(data, dict) else {}
