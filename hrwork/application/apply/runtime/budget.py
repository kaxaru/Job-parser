"""Единый бюджет потенциальных отправок. Открывается под блокировкой браузера."""
from dataclasses import dataclass
from datetime import date

from hrwork.application.apply import hh_sync
from hrwork.application.apply.outcome import ApplyOutcome
from hrwork.application.apply.runtime import attempts, quota
from hrwork.application.apply.runtime.store import store
from hrwork.config import log
from hrwork.infrastructure.storage.followup import JournalRow


@dataclass
class ApplyBudget:
    remaining: int
    blocked: set[str]
    stopped: bool = False
    streak: int = 0

    @property
    def available(self) -> bool:
        return self.remaining > 0 and not self.stopped

    def record(self, outcome: ApplyOutcome) -> None:
        if outcome in (ApplyOutcome.APPLIED, ApplyOutcome.UNCONFIRMED):
            self.remaining -= 1
            self.streak = self.streak + 1 if outcome is ApplyOutcome.UNCONFIRMED else 0
        elif outcome is ApplyOutcome.CAPTCHA:
            self.stopped = True

    @classmethod
    def open(cls, daily_cap: int, rolling_cap: int, limit: int | None = None) -> 'ApplyBudget':
        rows = store.applied_log()
        blocked = {str(r['id']) for r in rows if r.get('id')}
        today = date.today()
        reserved = 0
        for vid, item in attempts.recoveries().items():
            ts = quota.journal_ts(item['ts'])
            if ts is None:
                raise ValueError(f'{vid}: неверное время резерва')
            same_day = quota.local_date(ts) == today
            if 'receipt' in item:
                # Повторяем только локальные операции. Не инкрементируем счётчик второй раз.
                if item['drop_form']:
                    store.remove_form(vid)
                store.mark_applied(vid)
                if vid not in blocked:
                    store.log_applied(JournalRow(**item['receipt']))
                    rows.append({'id': vid, 'ts': item['ts']})
                    blocked.add(vid)
                if same_day:
                    store.reconcile_quota(item['target'])
                log.warning('{}: восстановлен учёт подтверждённого отклика', vid)
            if vid in blocked:
                attempts.release(vid)
            else:
                # Синк пока не нашёл подтверждения. Вакансия блокируется и после выхода из окна.
                blocked.add(vid)
                rows.append({'id': vid, 'ts': item['ts']})
                reserved += int(same_day)
                log.warning('{}: отправка требует сверки с HH, автоматический повтор запрещён', vid)
        daily = daily_cap - hh_sync._reconciled_today() - reserved
        window = rolling_cap - quota.applied_in_window(rows)
        room = min(daily, window)
        if limit is not None:
            room = min(room, limit)
        log.info('Бюджет попыток: сутки {}, окно {}ч {}, запуск {}, без подтверждения сегодня {}',
                 daily, quota.ROLLING_WINDOW_H, window, max(room, 0), reserved)
        return cls(max(room, 0), blocked)
