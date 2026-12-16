"""Запустить команду интерпретатором проектного `.venv3`, а не системным Python.

Зачем: pre-commit-хуки объявлены с `language: system` и получают `python` из PATH. Если в
PATH первым стоит системный Python другой версии, хук либо падает на импортах, либо
проверяет не то окружение. Обёртка находит venv проекта (`./.venv3` по README или
`../.venv3` у автора, плюс `.venv`) и запускает переданную команду ЕГО Python 3.10.

Использование в `.pre-commit-config.yaml`:
    entry: python tools/venv_python.py -m pytest -q
Системный `python` нужен только чтобы выполнить эту обёртку; дальше работает venv.
"""
import os
import subprocess
import sys
from pathlib import Path

REQUIRED = (3, 10)
ROOT = Path(__file__).resolve().parents[1]
VENV_ROOTS = (ROOT / ".venv3", ROOT.parent / ".venv3", ROOT / ".venv", ROOT.parent / ".venv")


def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _is_required_python(exe: Path) -> bool:
    if not exe.is_file():
        return False
    probe = ("import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')")
    try:
        out = subprocess.run([str(exe), "-c", probe], capture_output=True, text=True,
                             timeout=15, check=False)
    except OSError:
        return False
    return out.returncode == 0 and out.stdout.strip() == ".".join(str(x) for x in REQUIRED)


def find_project_python() -> Path | None:
    for venv in VENV_ROOTS:
        exe = _venv_python(venv)
        if _is_required_python(exe):
            return exe
    return None


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python tools/venv_python.py <command> [args...]", file=sys.stderr)
        return 2
    exe = find_project_python()
    if exe is None:
        print("Не найден проектный .venv3 с Python "
              f"{'.'.join(str(x) for x in REQUIRED)} — проверены:", file=sys.stderr)
        for venv in VENV_ROOTS:
            print(f"  {_venv_python(venv)}", file=sys.stderr)
        return 1
    return subprocess.run([str(exe), *sys.argv[1:]], check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
