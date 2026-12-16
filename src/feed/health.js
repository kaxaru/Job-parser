/* Центр здоровья источников (IDEA.4): рендер `GET /api/health/history` в пустой div
   общего диалога. Контракт: async renderHealth(root, signal); ошибку сети/HTTP/JSON
   пробрасываем вызывающему (он показывает сбой и кнопку обновления). Все строки из
   ответа экранируются `esc` из model.js — сервер отдаёт их из файлов порталов. */

import { esc } from './model.js';

const API = '/api/health/history';
const DASH = '—';
const STATUS_LABELS = {
  ok: 'ok',
  degraded: 'неполный сбор',
  failed: 'отказ',
  skipped: 'пропуск',
  unknown: 'нет данных',
};

function fmtText(value) {
  return typeof value === 'string' && value !== '' ? esc(value) : DASH;
}

function fmtNum(value) {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : DASH;
}

function fmtBool(value) {
  return value === true ? 'да' : value === false ? 'нет' : DASH;
}

function fmtPct(ratio) {
  return typeof ratio === 'number' && Number.isFinite(ratio)
    ? `${Math.round(ratio * 100)}%` : DASH;
}

function fmtTime(value) {
  if (value === null || value === undefined || value === '') return DASH;
  const d = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(d.getTime())) return DASH;
  const date = d.toLocaleDateString('ru-RU');
  const time = d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
  return `${date} ${time}`;
}

function fmtAge(hours) {
  if (typeof hours !== 'number' || !Number.isFinite(hours)) return DASH;
  return `${hours} ч`;
}

function statusClass(status) {
  if (status === 'ok') return 'insight-good';
  if (status === 'degraded' || status === 'failed') return 'insight-warning';
  return 'insight-note';
}

function statusText(status) {
  const key = typeof status === 'string' && status ? status : 'unknown';
  return `${STATUS_LABELS[key] || key} (${key})`;
}

function statusBadge(status) {
  const key = typeof status === 'string' && status ? status : 'unknown';
  return `<span class="${statusClass(key)}">${esc(statusText(key))}</span>`;
}

function sourceErrors(sources) {
  const out = [];
  for (const [name, rec] of sources) {
    const err = rec && typeof rec === 'object' ? rec.error : null;
    if (typeof err === 'string' && err) out.push({ name, error: err });
  }
  return out;
}

function errorLine(name, error) {
  return `<li><strong>${fmtText(name)}:</strong> ${esc(error)}</li>`;
}

function renderSourcesTable(sources) {
  if (!sources.length) {
    return '<p class="insight-note">Источники в отчёте отсутствуют.</p>';
  }
  const rows = sources.map(([name, rec]) => {
    const s = rec && typeof rec === 'object' ? rec : {};
    return `<tr>
      <td>${fmtText(name)}</td>
      <td><span class="${statusClass(s.status)}">${fmtText(s.status)}</span></td>
      <td>${fmtNum(s.fresh)}</td>
      <td>${fmtNum(s.prior)}</td>
      <td>${fmtNum(s.carried)}</td>
      <td>${fmtNum(s.total)}</td>
      <td>${fmtNum(s.enriched)}</td>
      <td>${fmtNum(s.duration_s)}</td>
    </tr>`;
  }).join('');
  return `<div class="insight-scroll"><table>
    <thead><tr>
      <th>Источник</th><th>Статус</th><th>Свежие</th><th>Прошлые</th>
      <th>Перенесённые</th><th>Всего</th><th>Полные (enriched)</th><th>Длительность, с</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

function renderDescription(desc) {
  if (desc?.available !== true) {
    return '<p class="insight-note">Полнота описаний в старых данных не записана.</p>';
  }
  const bySource = desc.by_source && typeof desc.by_source === 'object'
    ? Object.entries(desc.by_source) : [];
  const rows = bySource.map(([name, rec]) => {
    const r = rec && typeof rec === 'object' ? rec : {};
    return `<tr>
      <td>${fmtText(name)}</td>
      <td>${fmtNum(r.described)}</td>
      <td>${fmtNum(r.total)}</td>
      <td>${fmtPct(r.ratio)}</td>
    </tr>`;
  }).join('');
  const table = bySource.length ? `<div class="insight-scroll"><table>
    <thead><tr><th>Источник</th><th>С описанием</th><th>Всего</th><th>Доля</th></tr></thead>
    <tbody>${rows}</tbody>
  </table></div>` : '';
  return `<div class="insight-grid">
      <div class="insight-stat"><strong>${fmtPct(desc.ratio)}</strong><span>описания</span></div>
      <div class="insight-stat"><strong>${fmtNum(desc.described)}</strong><span>с непустым описанием</span></div>
      <div class="insight-stat"><strong>${fmtNum(desc.total)}</strong><span>всего записей</span></div>
    </div>
    <p class="insight-note">Считается по фактическим данным описания, отдельно от флага enriched.</p>
    ${table}`;
}

function renderHistory(history) {
  if (!history.length) {
    return '<p class="insight-note">История прогонов пока пуста.</p>';
  }
  const rows = history.map((entry) => {
    const e = entry && typeof entry === 'object' ? entry : {};
    const sources = e.sources && typeof e.sources === 'object'
      ? Object.entries(e.sources) : [];
    const fresh = [];
    const carried = [];
    for (const [, rec] of sources) {
      if (rec && typeof rec === 'object') {
        if (typeof rec.fresh === 'number') fresh.push(rec.fresh);
        if (typeof rec.carried === 'number') carried.push(rec.carried);
      }
    }
    const freshSum = fresh.length ? fresh.reduce((a, b) => a + b, 0) : null;
    const carriedSum = carried.length ? carried.reduce((a, b) => a + b, 0) : null;
    const degraded = Array.isArray(e.degraded) ? e.degraded.filter(x => typeof x === 'string') : [];
    const errors = sourceErrors(sources)
      .map(({ name, error }) => `${name}: ${error}`)
      .join('; ');
    const desc = e.description && typeof e.description === 'object' ? e.description : {};
    return `<tr>
      <td>${fmtTime(e.finished_at)}</td>
      <td><span class="${statusClass(e.status)}">${fmtText(e.status)}</span></td>
      <td>${fmtBool(e.saved)}</td>
      <td>${fmtNum(e.total)}</td>
      <td>${fmtNum(freshSum ?? undefined)}</td>
      <td>${fmtNum(carriedSum ?? undefined)}</td>
      <td>${degraded.length ? degraded.map(x => esc(x)).join(', ') : DASH}</td>
      <td>${desc.available === true ? fmtPct(desc.ratio) : DASH}</td>
      <td>${errors ? esc(errors) : DASH}</td>
    </tr>`;
  }).join('');
  return `<div class="insight-scroll"><table>
    <thead><tr>
      <th>Завершён</th><th>Статус</th><th>Сохранён</th><th>Всего</th>
      <th>Свежие</th><th>Перенесённые</th><th>Деградировали</th><th>Описания</th><th>Ошибки</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

function renderProfiles(profiles, sync) {
  if (!profiles.length) {
    const lastSync = sync && typeof sync === 'object' ? fmtTime(sync.last_sync) : DASH;
    const tail = lastSync === DASH ? '' : ` Последний синк: ${lastSync}.`;
    return `<p class="insight-note">Профили пока недоступны.${tail}</p>`;
  }
  const rows = profiles.map((raw) => {
    const p = raw && typeof raw === 'object' ? raw : {};
    return `<tr>
      <td>${fmtText(p.code)}</td>
      <td>${fmtText(p.label)}</td>
      <td>${fmtText(p.session)}</td>
      <td>${fmtTime(p.session_checked)}</td>
      <td>${fmtNum(p.applied)}</td>
      <td>${fmtNum(p.today)}</td>
      <td>${fmtNum(p.window24)}</td>
      <td>${fmtNum(p.window_cap)}</td>
      <td>${fmtTime(p.window_free_at)}</td>
      <td>${fmtTime(p.last_applied)}</td>
      <td>${fmtTime(p.last_sync)}</td>
    </tr>`;
  }).join('');
  return `<div class="insight-scroll"><table>
    <thead><tr>
      <th>Код</th><th>Профиль</th><th>Сессия</th><th>Проверена</th>
      <th>Отклики</th><th>Сегодня</th><th>24 ч</th><th>Лимит</th>
      <th>Свободно в</th><th>Последний отклик</th><th>Последний синк</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

export async function renderHealth(root, signal) {
  const response = await fetch(API, {
    signal,
    headers: { Accept: 'application/json' },
  });
  if (!response?.ok) {
    throw new Error(`HTTP ${response?.status ?? 'error'}`);
  }
  const payload = await response.json();
  const data = payload && typeof payload === 'object' ? payload : {};
  const cur = data.current && typeof data.current === 'object' ? data.current : {};
  const last = data.last_success && typeof data.last_success === 'object' ? data.last_success : {};
  const desc = data.description && typeof data.description === 'object' ? data.description : {};
  const history = Array.isArray(data.history) ? data.history : [];
  const profiles = Array.isArray(data.profiles) ? data.profiles : [];
  const sync = data.sync && typeof data.sync === 'object' ? data.sync : {};
  const degraded = Array.isArray(cur.degraded) ? cur.degraded.filter(x => typeof x === 'string') : [];
  const sources = cur.sources && typeof cur.sources === 'object'
    ? Object.entries(cur.sources) : [];
  const errors = sourceErrors(sources);
  const before = cur.cache_before && typeof cur.cache_before === 'object' ? cur.cache_before : {};

  const lastSaved = data.last_saved && typeof data.last_saved === 'object' ? data.last_saved : {};
  const out = [];
  out.push('<h3>Состояние источников</h3>');
  out.push('<div class="insight-grid">');
  out.push(`<div class="insight-stat"><strong>${statusBadge(data.status || cur.status || 'unknown')}</strong><span>статус последнего прогона</span></div>`);
  out.push(`<div class="insight-stat"><strong>${fmtTime(last.finished_at)}</strong><span>последний успешный сбор (ok)</span></div>`);
  const savedStamp = fmtTime(lastSaved.finished_at);
  if (lastSaved.finished_at && lastSaved.finished_at !== last.finished_at) {
    out.push(`<div class="insight-stat"><strong>${savedStamp}</strong><span>последний сохранённый срез (${fmtText(lastSaved.status)})</span></div>`);
  }
  out.push(`<div class="insight-stat"><strong>${fmtAge(data.cache_age_hours)}</strong><span>возраст кеша; записан ${fmtTime(data.collected_at)}</span></div>`);
  out.push(`<div class="insight-stat"><strong>${fmtNum(cur.total)}</strong><span>вакансий в срезе</span></div>`);
  out.push('</div>');
  if (degraded.length) {
    out.push(`<p class="insight-warning">Неполные данные: ${degraded.map(x => esc(x)).join(', ')}</p>`);
  }
  if (typeof data.profiles_error === 'string' && data.profiles_error) {
    out.push(`<p class="insight-warning">Профили: ${esc(data.profiles_error)}</p>`);
  }

  out.push('<h3>Последний прогон</h3>');
  out.push('<div class="insight-scroll"><table><tbody>');
  out.push(`<tr><th>Начат</th><td>${fmtTime(cur.started_at)}</td></tr>`);
  out.push(`<tr><th>Завершён</th><td>${fmtTime(cur.finished_at)}</td></tr>`);
  out.push(`<tr><th>Принудительно</th><td>${fmtBool(cur.force)}</td></tr>`);
  out.push(`<tr><th>Сохранён</th><td>${fmtBool(cur.saved)}</td></tr>`);
  out.push(`<tr><th>Кеш до прогона</th><td>${fmtTime(before.collected_at)} / ${fmtNum(before.count)}</td></tr>`);
  out.push('</tbody></table></div>');
  out.push('<h3>Источники</h3>');
  out.push(renderSourcesTable(sources));

  out.push('<h3>Причины отказов</h3>');
  if (errors.length) {
    out.push(`<ul>${errors.map(({ name, error }) => errorLine(name, error)).join('')}</ul>`);
  } else if (typeof cur.last_error === 'string' && cur.last_error) {
    out.push(`<p class="insight-warning">${esc(cur.last_error)}</p>`);
  } else {
    out.push('<p class="insight-note">Ошибки источников не записаны.</p>');
  }

  out.push('<h3>Полнота описаний</h3>');
  out.push(renderDescription(desc));

  out.push('<h3>История прогонов</h3>');
  out.push(renderHistory(history));

  out.push('<h3>Профили и синк</h3>');
  out.push(renderProfiles(profiles, sync));
  root.innerHTML = out.join('');
}
