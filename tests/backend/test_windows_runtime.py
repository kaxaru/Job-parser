"""Windows-only: скрытая крон-обёртка ждёт `.bat` и возвращает его код (P1.2/P2.4).

Проверка не поднимает HH, браузер или сеть: временный `.bat` завершается заданным кодом.
До исправления `run_hidden.vbs` запускал `.bat` с `wait=False` и сразу выходил с кодом 0,
поэтому планировщик не видел ни падения сбора, ни провала откликов.
"""
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32",
                                reason="WScript/CMD — только Windows")

ROOT = Path(__file__).resolve().parents[2]
RUN_HIDDEN = ROOT / "cron" / "run_hidden.vbs"
VENV_ROOTS = (ROOT / ".venv3", ROOT.parent / ".venv3", ROOT / ".venv", ROOT.parent / ".venv")


def _run(bat: Path | None = None) -> subprocess.CompletedProcess[str]:
    argv = ["cscript", "//nologo", str(RUN_HIDDEN)]
    if bat is not None:
        argv.append(str(bat))
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_run_hidden_waits_and_returns_the_batch_exit_code(tmp_path, exit_code):
    bat = tmp_path / f"exit_{exit_code}.bat"
    bat.write_text(f"@echo off\r\nexit /b {exit_code}\r\n", encoding="ascii")

    result = _run(bat)

    assert result.returncode == exit_code


def test_run_hidden_without_argument_returns_1():
    assert _run().returncode == 1


def test_venv_launcher_prefers_the_project_python():
    project_python = next(
        (venv / "Scripts" / "python.exe" for venv in VENV_ROOTS
         if (venv / "Scripts" / "python.exe").is_file()), None)
    if project_python is None:
        pytest.skip("проектный .venv3 не создан")

    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "venv_python.py"),
         "-c", "import sys; print(sys.executable)"],
        capture_output=True, text=True, timeout=30, check=False)

    assert result.returncode == 0
    assert Path(result.stdout.strip()).resolve() == project_python.resolve()
