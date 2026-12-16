/* Панель ручной сверки спорных откликов (IDEA.6, `GET/POST /api/review`).

   Данные только читаются/подтверждаются: отправку отклика панель не запускает.
   Безопасный DOM (createElement/textContent) — имена вакансий и причины приходят из
   чужих данных. Ссылка на hh.ru строится ТОЛЬКО из проверенного числового id.
   Успешный POST (не отказ) шлёт `review-resolved` всплывающим событием — по нему
   main.js обновляет оверлей ленты. */
const HH_VACANCY_ID_RX = /^\d{1,20}$/;
const REVIEW_ENDPOINT = 'api/review';
const REVIEW_NOTE = 'Откройте вакансию под указанным профилем и проверьте отклик на HH. '
  + '«Отклик есть» запишет его в журнал без повторной отправки.';
const REVIEW_EMPTY = 'Спорных откликов нет.';
const RELEASE_NOTE = '«Отклика нет» освободит слот: автоматика сможет снова рассмотреть '
  + 'вакансию и отправить отклик позже. Сама сверка ничего не отправляет.';
const RELEASE_CONFIRM = 'Снять резерв? Автоматика снова сможет рассмотреть вакансию '
  + 'и отправить отклик позже. Сверка ничего не отправляет.';

function hhVacancyUrl(id) {
  const s = String(id ?? '');
  return HH_VACANCY_ID_RX.test(s) ? `https://hh.ru/vacancy/${s}` : '';
}

function vacancyFromMap(id, vacanciesById) {
  if (!vacanciesById || typeof vacanciesById !== 'object') return null;
  const v = vacanciesById[id];
  return v && typeof v === 'object' ? v : null;
}

function formatWhen(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  return d.toLocaleString('ru-RU');
}

function node(tag, className = '', text = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== null) el.textContent = text;
  return el;
}

async function requestJson(url, options, signal) {
  const response = await fetch(url, { cache: 'no-store', ...options, signal });
  let body = null;
  try {
    body = await response.json();
  } catch { /* не-JSON тело ошибки: покажем HTTP-статус */ }
  return { ok: response.ok, status: response.status, body };
}

function statsGrid(data) {
  const grid = node('div', 'insight-grid');
  const count = Number.isFinite(data.count) ? data.count : (data.items || []).length;
  const reserved = Number.isFinite(data.reserved_today) ? data.reserved_today : 0;
  for (const [value, label] of [[count, 'Спорных откликов'], [reserved, 'Резервов на сегодня']]) {
    const box = node('div', 'insight-stat');
    box.appendChild(node('strong', '', String(value)));
    box.appendChild(node('span', '', label));
    grid.appendChild(box);
  }
  return grid;
}

function actionsCell(item, context) {
  const box = node('div', 'insight-actions');
  const buttons = [];
  const make = (action, label, title) => {
    const button = node('button', '', label);
    button.type = 'button';
    button.title = title;
    button.addEventListener('click', () => context.runAction(item, action, buttons));
    buttons.push(button);
    box.appendChild(button);
  };
  make('applied', 'Отклик есть', 'Подтвердить по факту HH: засчитать отклик один раз');
  if (item.can_release !== false) {
    make('not_applied', 'Отклика нет', 'Снять резерв: отклика на HH нет');
  }
  return box;
}

function rowFor(item, context) {
  const row = node('tr');
  const code = String(item.account ?? '');
  const profileLabel = String(item.profile?.label ?? code ?? '');
  const profileText = code && code !== profileLabel ? `${profileLabel} (${code})` : profileLabel;
  const profileCell = node('td');
  profileCell.appendChild(node('span', '', profileText || '—'));
  row.appendChild(profileCell);

  const id = String(item.id ?? '');
  const known = vacancyFromMap(id, context.vacanciesById);
  const name = String(item.name || known?.name || `Вакансия ${id}`.trim());
  const employer = String(item.employer || known?.employer || '');
  const href = hhVacancyUrl(id);
  const vacancyCell = node('td');
  if (href) {
    const link = node('a', '', name);
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    vacancyCell.appendChild(link);
  } else {
    vacancyCell.appendChild(node('span', '', name));
  }
  if (employer) vacancyCell.appendChild(node('div', 'insight-note', employer));
  row.appendChild(vacancyCell);

  const ts = String(item.ts ?? '');
  const timeCell = node('td');
  const when = node('span', '', formatWhen(ts));
  if (ts) when.title = ts;
  timeCell.appendChild(when);
  row.appendChild(timeCell);

  const reasonCell = node('td');
  const reason = String(item.reason_label || item.reason || '—');
  reasonCell.appendChild(node('span', 'insight-warning', reason));
  if (item.reserved_today) {
    reasonCell.appendChild(node('div', 'insight-note', 'Слот дня зарезервирован'));
  }
  row.appendChild(reasonCell);

  const actionsTd = node('td');
  actionsTd.appendChild(actionsCell(item, context));
  row.appendChild(actionsTd);
  return row;
}

function draw(root, data, context) {
  const nodes = [];
  nodes.push(node('h3', '', 'Сверка спорных откликов'));
  if (Array.isArray(data.errors) && data.errors.length) {
    const text = data.errors
      .map(e => `Профиль ${e?.account ?? '?'}: ${e?.error ?? 'ошибка чтения'}`)
      .join('; ');
    nodes.push(node('p', 'insight-warning', `Часть состояния не прочитана — ${text}`));
  }
  const items = Array.isArray(data.items) ? data.items : [];
  if (!items.length) {
    if (!data.errors?.length) nodes.push(node('p', 'insight-note insight-good', REVIEW_EMPTY));
  } else {
    nodes.push(node('p', 'insight-note', REVIEW_NOTE));
    if (items.some(item => item.can_release !== false)) {
      nodes.push(node('p', 'insight-note', RELEASE_NOTE));
    }
    nodes.push(statsGrid(data));
    const scroll = node('div', 'insight-scroll');
    const table = node('table');
    const head = node('thead');
    const headRow = node('tr');
    for (const title of ['Профиль', 'Вакансия', 'Время', 'Причина', 'Действия']) {
      headRow.appendChild(node('th', '', title));
    }
    head.appendChild(headRow);
    table.appendChild(head);
    const body = node('tbody');
    for (const item of items) body.appendChild(rowFor(item, context));
    table.appendChild(body);
    scroll.appendChild(table);
    nodes.push(scroll);
  }
  nodes.push(context.message);
  root.replaceChildren(...nodes);
}

export async function renderReview(root, signal, vacanciesById = {}) {
  const initial = await requestJson(REVIEW_ENDPOINT, {}, signal);
  if (signal?.aborted) return;
  if (!initial.ok) {
    const detail = initial.body?.message || initial.body?.error || '';
    throw new Error(`review: HTTP ${initial.status}${detail ? ` — ${detail}` : ''}`);
  }
  if (!initial.body || !Array.isArray(initial.body.items)) {
    throw new Error('review: неверный формат ответа');
  }

  const message = node('p', 'insight-warning review-message');
  const context = {
    vacanciesById,
    message,
    async runAction(item, action, buttons) {
      if (signal?.aborted) return;
      if (action === 'not_applied' && typeof globalThis.confirm === 'function'
          && !globalThis.confirm(RELEASE_CONFIRM)) return;
      for (const b of buttons) b.disabled = true;
      message.textContent = '';
      try {
        const result = await requestJson(REVIEW_ENDPOINT, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            id: String(item.id ?? ''),
            account: String(item.account ?? ''),
            action,
            ts: String(item.ts ?? ''),
          }),
        }, signal);
        if (signal?.aborted) return;
        if (!result.ok) {
          const detail = result.body?.message || result.body?.error || `HTTP ${result.status}`;
          throw new Error(detail);
        }
        root.dispatchEvent(new Event('review-resolved', { bubbles: true }));
        const fresh = await requestJson(REVIEW_ENDPOINT, {}, signal);
        if (signal?.aborted) return;
        if (!fresh.ok || !fresh.body || !Array.isArray(fresh.body.items)) {
          throw new Error('список не перезагрузился');
        }
        message.textContent = '';
        draw(root, fresh.body, context);
      } catch (error) {
        if (signal?.aborted) return;
        for (const b of buttons) b.disabled = false;
        message.textContent = `Не удалось: ${error?.message || error}`;
      }
    },
  };
  draw(root, initial.body, context);
}
