"""Межпроцессная запись отметок (RFC-004, R21).

Писателей `marks.json` несколько ПРОЦЕССОВ: сервер ленты, кроны аккаунтов, синк. Без общей
блокировки «прочитал -> изменил -> записал» теряет чужую запись, а потерянная отметка «отказ»
оборачивается необратимым откликом.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from hrwork.infrastructure.storage import filelock, marks

ROOT = Path(__file__).resolve().parents[3]

_WRITER = r"""
import sys
from pathlib import Path
from hrwork.infrastructure.storage import marks
marks.MARKS_FILE = Path(sys.argv[1])
prefix, rounds, status = sys.argv[2], int(sys.argv[3]), sys.argv[4]
for i in range(rounds):
    marks.update_marks(lambda cur, i=i: {**cur, f"{prefix}{i}": status})
"""

# Падение ПОСЛЕ записи и без единого finally: OS обязана отпустить блокировку сама.
_CRASH_WRITER = r"""
import os
import sys
from pathlib import Path
from hrwork.infrastructure.storage import marks
marks.MARKS_FILE = Path(sys.argv[1])
marks.update_marks(lambda cur: {**cur, sys.argv[2]: sys.argv[3]})
os._exit(7)
"""


def test_concurrent_writers_keep_every_mark(tmp_path):
    target = tmp_path / "marks.json"
    writers = [subprocess.Popen([sys.executable, "-c", _WRITER, str(target), prefix, "60", status],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
               for prefix, status in (("a", "applied"), ("r", "rejected"))]
    for w in writers:
        _, err = w.communicate(timeout=120)
        assert w.returncode == 0, err.decode("utf-8", "replace")[-2000:]
    result = json.loads(target.read_text(encoding="utf-8"))
    assert len(result) == 120
    assert [result[f"r{i}"] for i in range(60)] == ["rejected"] * 60
    assert [result[f"a{i}"] for i in range(60)] == ["applied"] * 60


def test_writer_fails_instead_of_writing_without_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(marks, "MARKS_FILE", tmp_path / "marks.json")
    monkeypatch.setattr(marks, "MARKS_LOCK_TIMEOUT_S", 1.0)
    with (filelock.file_lock(tmp_path / "marks.json.lock", timeout=1.0),   # держит «другой писатель»
          pytest.raises(filelock.FileLockTimeout) as err):
        marks.update_marks(lambda cur: {**cur, "1": "rejected"})
    assert str(err.value) == "marks.json.lock: блокировку не дали за 1 с"
    assert not (tmp_path / "marks.json").exists()


def test_lock_is_free_again_after_the_block(tmp_path):
    lock = tmp_path / "x.lock"
    with filelock.file_lock(lock, timeout=1.0):
        pass
    with filelock.file_lock(lock, timeout=0.1):
        entered = True
    assert entered is True


# R2-P2.5: проверяем ВОССТАНОВЛЕНИЕ, а не порядок вызовов. Процесс записал метку и умер
# без очистки: lock-файл остался, но ОС сняла блокировку вместе с процессом. Следующий
# писатель обязан открыть файл и дописать свою метку, не потеряв чужую.
def test_next_writer_after_a_crashed_process_keeps_the_saved_mark(tmp_path, monkeypatch):
    target = tmp_path / "marks.json"
    monkeypatch.setattr(marks, "MARKS_FILE", target)
    crashed = subprocess.run(
        [sys.executable, "-c", _CRASH_WRITER, str(target), "1", "rejected"],
        cwd=ROOT, capture_output=True, timeout=120,
    )
    assert crashed.returncode == 7, crashed.stderr.decode("utf-8", "replace")[-2000:]

    marks.update_marks(lambda cur: {**cur, "2": "rejected"})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "1": "rejected", "2": "rejected"}


@pytest.mark.parametrize("leftover, content", [
    ("marks.json.lock", b""),                    # блокировка отпущена, пустой файл остался
    ("marks.json.tmp", b'{"partial":'),          # крэш между записью tmp и os.replace
])
def test_artifact_of_a_crashed_writer_does_not_block_or_corrupt(
        tmp_path, monkeypatch, leftover, content):
    target = tmp_path / "marks.json"
    target.write_text(json.dumps({"1": "rejected"}), encoding="utf-8")
    (tmp_path / leftover).write_bytes(content)
    monkeypatch.setattr(marks, "MARKS_FILE", target)
    monkeypatch.setattr(marks, "MARKS_LOCK_TIMEOUT_S", 1.0)

    marks.update_marks(lambda cur: {**cur, "2": "rejected"})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "1": "rejected", "2": "rejected"}


# R2-P2.5: сбой МЕЖДУ записью tmp и replace не должен испортить рабочий marks.json.
# Повторное открытие после сбоя видит старые метки, а следующий писатель — обе.
def test_failed_replace_keeps_previous_marks_for_the_next_open(tmp_path, monkeypatch):
    target = tmp_path / "marks.json"
    target.write_text(json.dumps({"1": "rejected"}), encoding="utf-8")
    monkeypatch.setattr(marks, "MARKS_FILE", target)

    def crash_before_replace(path, data, *, indent=None):
        path.with_name(path.name + ".tmp").write_text("{partial", encoding="utf-8")
        raise OSError("crash before replace")

    with monkeypatch.context() as m:
        m.setattr(marks, "atomic_write_json", crash_before_replace)
        with pytest.raises(OSError, match="crash before replace"):
            marks.update_marks(lambda cur: {**cur, "2": "applied"})

    assert json.loads(target.read_text(encoding="utf-8")) == {"1": "rejected"}
    marks.update_marks(lambda cur: {**cur, "2": "applied"})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "1": "rejected", "2": "applied"}
