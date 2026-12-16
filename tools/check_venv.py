"""Гейт окружения для pre-commit: коммит идёт из проектного .venv3, а не из системного Python.

Хуки объявлены с `language: system`, а Python-команды идут через
`tools/venv_python.py`: он находит проектный `.venv3` и запускает проверку ЕГО
интерпретатором даже тогда, когда системный `python` другой версии. Этот файл — вторая
линия: если хук всё же запустили напрямую системным Python (или venv не тот), проверяем
и ВЕРСИЮ, и принадлежность к проектному окружению.

Проверяем именно путь/префикс, а не только версию: системный Python 3.10 без зависимостей
проекта дал бы ту же груду `ModuleNotFoundError`, что и 3.14 (инцидент 07.08.2026).
"""
import sys
from pathlib import Path

REQUIRED = (3, 10)
ROOT = Path(__file__).resolve().parents[1]


def _venv_roots() -> tuple[Path, ...]:
    """Где README/автор держат venv: внутри репо (.venv3) или рядом с ним (../.venv3)."""
    return (ROOT / ".venv3", ROOT.parent / ".venv3", ROOT / ".venv", ROOT.parent / ".venv")


def _project_prefixes() -> tuple[Path, ...]:
    return tuple(root.resolve() for root in _venv_roots() if root.is_dir())


def is_project_venv() -> bool:
    return Path(sys.prefix).resolve() in _project_prefixes()


def main() -> int:
    if sys.version_info[:2] != REQUIRED:
        got = ".".join(str(x) for x in sys.version_info[:3])
        want = ".".join(str(x) for x in REQUIRED)
        print(f"Не тот Python: {got}, нужен {want} из .venv3.")
        print("Активируй окружение и повтори — см. CLAUDE.md, раздел «Ловушки окружения»:")
        print(r"    ..\.venv3\Scripts\activate")
        print("Либо разово в обход проверок: git commit --no-verify")
        return 1
    if not is_project_venv():
        print(f"Python {sys.prefix} не является проектным .venv3.")
        print("Хуки должны идти через .venv3: см. tools/venv_python.py и CLAUDE.md.")
        print("Либо разово в обход проверок: git commit --no-verify")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
