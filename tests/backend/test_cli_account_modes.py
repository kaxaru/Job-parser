"""Какие режимы CLI доступны не-основному аккаунту (RFC-004, R7).

Второму аккаунту открыт только `autoclick`. Сбор и лента пишут ОБЩИЙ кеш и сверяют его с
запросами и городами профиля — от второго профиля кеш пересобрался бы под него; сервер
отдаёт журналы всех аккаунтов; чаты и анкеты второму не нужны и отвечали бы фактами из
резюме основного.
"""
import argparse
import sys
from types import SimpleNamespace

import pytest

import hh
from hrwork.config import log
from hrwork.domain.account import HhAccount

MAIN = HhAccount(code="main", label="основной", data_dir=None)
ACC2 = HhAccount(code="acc2", label="B", data_dir=None)


@pytest.mark.parametrize("mode", list(hh.Mode))
def test_main_account_may_run_every_mode(mode):
    assert hh.account_mode_error(mode, MAIN) is None


def test_second_account_may_run_autoclick():
    assert hh.account_mode_error(hh.Mode.AUTOCLICK, ACC2) is None


@pytest.mark.parametrize("mode, expected", [
    (hh.Mode.ALL, "Аккаунт acc2: режим all только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.COLLECT, "Аккаунт acc2: режим collect только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.ENRICH, "Аккаунт acc2: режим enrich только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.ANALYZE, "Аккаунт acc2: режим analyze только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.DASHBOARD, "Аккаунт acc2: режим dashboard только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.FEED, "Аккаунт acc2: режим feed только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.SERVE, "Аккаунт acc2: режим serve только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.CHAT, "Аккаунт acc2: режим chat только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.FORMS, "Аккаунт acc2: режим forms только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
    (hh.Mode.HHAPI, "Аккаунт acc2: режим hhapi только для основного аккаунта (RFC-004) — сними HR_ACCOUNT"),
])
def test_second_account_is_refused_shared_and_main_only_modes(mode, expected):
    assert hh.account_mode_error(mode, ACC2) == expected


def test_dry_pool_flag_reports_the_pool_without_a_browser(monkeypatch):
    from hrwork.application.apply import dry_pool
    called: list[str] = []
    monkeypatch.setattr(dry_pool, "run", lambda write_eligible: called.append(("dry-pool", write_eligible)))
    hh._do_autoclick(argparse.Namespace(dry_pool=True, write_eligible=True))   # без login/sync/apply
    assert called == [("dry-pool", True)]


def test_refused_mode_stops_before_its_handler(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(hh, "ACCOUNT", ACC2)
    monkeypatch.setitem(hh._HANDLERS, hh.Mode.COLLECT, lambda args: called.append("collect"))
    with pytest.raises(SystemExit) as stop:
        hh.Mode.COLLECT.run(argparse.Namespace())
    assert str(stop.value) == ("Аккаунт acc2: режим collect только для основного аккаунта (RFC-004) — "
                               "сними HR_ACCOUNT")
    assert called == []


def _args(argv: list[str]) -> argparse.Namespace:
    return hh._build_parser().parse_args(argv)


@pytest.mark.parametrize("argv, expected", [
    (["forms", "--dry-pool"], "--dry-pool и --apply-limit допустимы только для autoclick"),
    (["forms", "--apply-limit", "1"], "--dry-pool и --apply-limit допустимы только для autoclick"),
    (["chat", "--send", "--dry"], "--dry допустим только для forms"),
    (["autoclick", "--write-eligible"], "--write-eligible требует --dry-pool"),
    (["autoclick", "--dry"],
     "autoclick: --dry относится к режиму forms; для просмотра пула без отправок "
     "используйте --dry-pool"),
    (["autoclick", "--limit", "5"],
     "autoclick: --limit относится к режиму forms; лимит откликов задаётся --apply-limit"),
    (["autoclick", "--only", "139559473"],
     "autoclick: --only относится к режимам chat/forms; отклики ограничиваются пулом, а не id"),
])
def test_autoclick_refuses_foreign_flags(argv, expected):
    assert hh.incompatible_args_error(_args(argv)) == expected


@pytest.mark.parametrize("argv, apply_limit, expected", [
    (["autoclick"], None, None),
    (["autoclick", "--apply-limit", "1"], 1, None),
    (["autoclick", "--apply-limit", "0"], 0,
     "autoclick: --apply-limit должен быть больше нуля (получено 0); "
     "отсутствие флага — лимит по умолчанию, явный 0 — ошибка"),
    (["autoclick", "--apply-limit", "-3"], -3,
     "autoclick: --apply-limit должен быть больше нуля (получено -3); "
     "отсутствие флага — лимит по умолчанию, явный 0 — ошибка"),
])
def test_apply_limit_missing_differs_from_explicit_zero(argv, apply_limit, expected):
    parsed = _args(argv)
    assert parsed.apply_limit == apply_limit
    assert hh.incompatible_args_error(parsed) == expected


def test_main_refuses_foreign_flag_before_the_autoclick_handler(monkeypatch):
    called: list[argparse.Namespace] = []
    monkeypatch.setattr(sys, "argv", ["hh.py", "autoclick", "--dry"])
    monkeypatch.setitem(hh._HANDLERS, hh.Mode.AUTOCLICK, lambda args: called.append(args))
    with pytest.raises(SystemExit) as stop:
        hh.main()
    assert str(stop.value) == ("autoclick: --dry относится к режиму forms; для просмотра пула "
                               "без отправок используйте --dry-pool")
    assert called == []          # обработчик не дошёл до браузера/сети


def test_dry_pool_is_allowed_and_has_no_apply_path():
    parsed = _args(["autoclick", "--dry-pool"])
    assert hh.incompatible_args_error(parsed) is None
    assert parsed.dry_pool is True
    assert parsed.apply_limit is None


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink = log.add(lambda m: lines.append(str(m).rstrip("\n")), format="{message}", level="DEBUG")
    yield lines
    log.remove(sink)


@pytest.mark.parametrize("status, exit_code", [
    ("failed", 1),          # кеш не сохранён -> отказ прогона
    ("degraded", None),     # срез сохранён, но неполный -> предупреждение, не отказ
    ("ok", None),
    ("skipped", None),      # свежий кеш -> сбор не запускался
])
def test_do_collect_maps_run_status_to_exit_code(monkeypatch, status, exit_code):
    async def fake_run_collect(force: bool) -> SimpleNamespace:
        return SimpleNamespace(status=status, degraded=("hh",), saved=status != "failed")

    monkeypatch.setattr(hh, "run_collect", fake_run_collect)
    if exit_code is None:
        hh._do_collect(argparse.Namespace(force=False))
    else:
        with pytest.raises(SystemExit) as stop:
            hh._do_collect(argparse.Namespace(force=False))
        assert stop.value.code == exit_code


def test_all_does_not_analyze_after_a_failed_collect(monkeypatch):
    called: list[str] = []

    def failed_collect(args: argparse.Namespace) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(hh, "_do_collect", failed_collect)
    monkeypatch.setattr(hh, "analyze", lambda: called.append("analyze"))
    with pytest.raises(SystemExit) as stop:
        hh._do_all(argparse.Namespace(force=False))
    assert stop.value.code == 1
    assert called == []


def test_failed_collect_says_reports_will_use_the_old_cache(monkeypatch, log_lines):
    async def fake_run_collect(force: bool) -> SimpleNamespace:
        return SimpleNamespace(status="failed", degraded=(), saved=False)

    monkeypatch.setattr(hh, "run_collect", fake_run_collect)
    with pytest.raises(SystemExit):
        hh._do_collect(argparse.Namespace(force=False))
    assert any("отчёты ниже будут построены из старого среза" in line.lower()
               for line in log_lines)
