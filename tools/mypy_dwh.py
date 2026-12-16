"""mypy для dwh_demo: запуск из его каталога, где лежат mypy.ini и пакеты etl/bi/dags.

Вынесено из inline-строки `.pre-commit-config.yaml`, чтобы хук шёл через
`tools/venv_python.py` (Python проектного `.venv3`) и не зависел от системного Python.
`cd` делает Python, а не shell: pre-commit исполняет entry напрямую, без оболочки.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    return subprocess.run([sys.executable, "-m", "mypy"], cwd=ROOT / "dwh_demo",
                          check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
