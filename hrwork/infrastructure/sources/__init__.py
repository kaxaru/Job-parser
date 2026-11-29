"""Источники вакансий (порталы-скраперы) + реестр Source.

Публичный API — из base; импорт конкретных источников ниже регистрирует их фабрики
(side-effect). Новый портал = модуль здесь + строка импорта.
"""
# Регистрация источников (side-effect импорта). HHSource регистрируется в base при импорте выше;
# hirify — здесь. Новый портал -> добавить строку.
from . import arbeitnow as _arbeitnow  # noqa: F401
from . import ashby as _ashby  # noqa: F401
from . import devitjobs as _devitjobs  # noqa: F401
from . import djinni as _djinni  # noqa: F401
from . import getmatch as _getmatch  # noqa: F401
from . import greenhouse as _greenhouse  # noqa: F401
from . import habr as _habr  # noqa: F401
from . import himalayas as _himalayas  # noqa: F401
from . import hirify as _hirify  # noqa: F401
from . import jobicy as _jobicy  # noqa: F401
from . import lever as _lever  # noqa: F401
from . import smartrecruiters as _smartrecruiters  # noqa: F401
from . import talanto as _talanto  # noqa: F401
from . import web3career as _web3career  # noqa: F401
from . import weworkremotely as _weworkremotely  # noqa: F401
from .base import Source, get_source, register_source

__all__ = ["Source", "get_source", "register_source"]
