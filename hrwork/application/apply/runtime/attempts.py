"""Журнал незавершённых действий одного аккаунта. Единственный писатель — владелец autoclick.lock."""
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from hrwork.config import ACCOUNT_DIR
from hrwork.infrastructure.storage import atomic_write_json
from hrwork.infrastructure.storage.followup import JournalRow

ATTEMPTS_FILE = ACCOUNT_DIR / 'apply_attempts.json'


def recoveries(path: Path | None = None) -> dict[str, dict[str, Any]]:
    # Битый журнал — стоп, а не пустой набор: иначе можно повторить необратимый клик.
    source = path or ATTEMPTS_FILE
    if not source.exists():
        return {}
    rows: dict[str, dict[str, Any]] = json.loads(source.read_text(encoding='utf-8'))
    return rows


def reserve(vid: str) -> None:
    rows = recoveries()
    if vid in rows:
        raise RuntimeError(f'{vid}: предыдущая попытка требует сверки')
    rows[vid] = {'ts': datetime.now().astimezone().isoformat()}
    atomic_write_json(ATTEMPTS_FILE, rows)


def pending(vid: str) -> bool:
    return vid in recoveries()


def release(vid: str) -> None:
    rows = recoveries()
    if rows.pop(vid, None) is not None:
        atomic_write_json(ATTEMPTS_FILE, rows)


def confirm(row: JournalRow, drop_form: bool, target: int) -> None:
    """Перед первой локальной записью сохраняем всё необходимое для повтора без браузера."""
    rows = recoveries()
    ts = rows.get(row.vid, {}).get('ts') or datetime.now().astimezone().isoformat()
    rows[row.vid] = {'ts': ts, 'receipt': {**asdict(row), 'ts': ts}, 'drop_form': drop_form,
                     'target': target}
    atomic_write_json(ATTEMPTS_FILE, rows)
