import { searchVacancies } from './kanban.js';
import { esc, fmtSal, resolveCur } from './model.js';

const time = stamp => new Date(stamp).toLocaleString('ru-RU', { dateStyle: 'medium', timeStyle: 'short' });

function salary(value) {
  if (!value) return 'не указана';
  // Сравниваем исходные суммы: колебание сегодняшнего курса не изменение зарплаты.
  return esc(fmtSal({ sal_from: value.from, sal_to: value.to, currency: value.currency }, resolveCur(value.currency)));
}

function describe(event) {
  switch (event.kind) {
    case 'gone': return 'Не найдена в полном срезе источника';
    case 'back': return `Снова в выдаче · перерыв в днях: ${esc(event.gone_days)}`;
    case 'republished': return `Обновлена дата публикации: ${time(event.from)} → ${time(event.to)}`;
    case 'salary': return `Зарплата: ${salary(event.from)} → ${salary(event.to)}`;
    case 'requirements': return [
      event.added.length && `Добавлены навыки: ${esc(event.added.join(', '))}`,
      event.removed.length && `Убраны навыки: ${esc(event.removed.join(', '))}`,
    ].filter(Boolean).join('<br>');
    default: return esc(event.kind);
  }
}

export function historyHTML(data, vacancy) {
  const heading = `<h3>${esc([vacancy?.name, vacancy?.employer, data.id].filter(Boolean).join(' · '))}</h3>`;
  if (data.error) return `${heading}<p class="insight-warning">Не удалось прочитать историю. Проверьте файл истории и журнал сбора.</p>`;
  if (!data.available) return `${heading}<p>Наблюдений пока нет. Проверьте ID. История пополняется при сборе свежих вакансий, а не при пересборке ленты.</p>`;
  const state = data.present ? 'В последней подтверждённой выдаче' : `Нет в выдаче с ${time(data.gone_since)}`;
  const rows = data.events.map(e => `<tr><td>${time(e.at)}</td><td>${describe(e)}</td></tr>`);
  return `${heading}<p class="insight-note">${esc(data.source)} · ${state}</p>
    <div class="insight-grid">
      <div class="insight-stat"><strong>${time(data.first_seen)}</strong>Впервые замечена</div>
      <div class="insight-stat"><strong>${time(data.last_seen)}</strong>Последний раз видели</div>
      <div class="insight-stat"><strong>${esc(data.seen_runs)}</strong>Сборов с вакансией</div>
    </div>
    <h3>Последние условия</h3><p>Зарплата: ${salary(data.salary)}</p>
    <p>Навыки: ${esc(data.techs.join(', ') || 'не указаны')}</p>
    <h3>Последние изменения</h3>${rows.length ? `<div class="insight-scroll"><table>
      <thead><tr><th>Когда заметили</th><th>Что изменилось</th></tr></thead>
      <tbody>${rows.reverse().join('')}</tbody></table></div>` : '<p>Изменений не зафиксировано.</p>'}
    <p class="insight-note">Даты относятся к сборам, не к публикации на портале. Перенос из кеша не считается появлением. Отсутствие в выдаче не означает, что вакансия закрыта.</p>`;
}

export function renderHistory(root, signal, vacanciesById, vid) {
  root.innerHTML = `<h3>История вакансии</h3>
    <form class="insight-actions"><label for="history-id">Название, компания или ID</label>
      <input id="history-id" required maxlength="1024" autocomplete="off"><button>Найти</button></form>
    <div class="history-result" aria-live="polite"></div>`;
  const input = root.querySelector('input');
  const result = root.querySelector('.history-result');
  let generation = 0;

  async function show(id) {
    const current = ++generation;
    input.value = id;
    result.textContent = 'Загружаю историю…';
    try {
      const response = await fetch(`/api/history?id=${encodeURIComponent(id)}`, { signal });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (!signal.aborted && current === generation) result.innerHTML = historyHTML(data, vacanciesById[id]);
    } catch (error) {
      if (signal.aborted || current !== generation) return;
      result.textContent = 'История недоступна. Повторите поиск или нажмите «Обновить».';
      console.error('История вакансии:', error);
    }
  }

  function search(value) {
    const query = value.trim();
    if (!query) return;
    if (Object.hasOwn(vacanciesById, query)) return show(query);
    const matches = searchVacancies(vacanciesById, query, 12);
    if (!matches.length) return show(query); // Вакансии уже может не быть в текущей ленте.
    generation++;
    result.innerHTML = '<p class="insight-note">Выберите вакансию из ленты или уточните запрос.</p>'
      + matches.map(v => `<p class="insight-actions"><button data-vid="${esc(v.id)}">${esc(v.name)} · ${esc(v.employer)} · ${esc(v.id)}</button></p>`).join('')
      + `<button data-vid="${esc(query)}">Искать по точному ID в истории</button>`;
  }
  root.querySelector('form').addEventListener('submit', event => {
    event.preventDefault();
    search(input.value);
  });
  result.addEventListener('click', event => {
    if (event.target.dataset.vid) show(event.target.dataset.vid);
  });
  if (vid) {
    input.value = vid;
    return search(vid);
  }
  result.textContent = 'Историю можно открыть прямо из вакансии. Для вакансии вне ленты введите её полный ID.';
}
