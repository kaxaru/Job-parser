/* Данные обзора нужны только при открытии. Каждый запрос получает свой узел:
   медленный ответ предыдущей вкладки не может затереть текущую, даже после «Обновить». */
import { renderAnalytics } from './analytics.js';
import { renderDuplicates } from './duplicates.js';
import { renderHealth } from './health.js';
import { renderHistory } from './history.js';
import { renderKanban } from './kanban.js';
import { renderReview } from './review.js';
import { renderSkills } from './skills.js';

const panels = {
  health: renderHealth, analytics: renderAnalytics, review: renderReview,
  history: renderHistory, kanban: renderKanban, skills: renderSkills, duplicates: renderDuplicates,
};

export function initInsights(vacanciesById, onResolved) {
  const dialog = document.getElementById('insights');
  if (!dialog?.showModal) return;
  const offline = globalThis.location?.protocol === 'file:';
  if (offline && (typeof DUPLICATE_GROUPS_PY === 'undefined' || !DUPLICATE_GROUPS_PY.length)) return;
  const open = document.getElementById('insights-open');
  const buttons = dialog.querySelectorAll('[data-panel]');
  const refresh = dialog.querySelector('#insights-refresh');
  const body = dialog.querySelector('.insight-body');
  const status = dialog.querySelector('#insights-status');
  let selected = 'health';
  let request;

  function canLeave() {
    return !body.firstElementChild?.dataset.dirty || confirm('Закрыть форму без сохранения изменений?');
  }

  async function load(panel, vid) {
    if (!canLeave()) return;
    request?.abort();
    request = new AbortController();
    const { signal } = request;
    selected = panel;
    for (const button of buttons) {
      button.setAttribute('aria-pressed', String(button.dataset.panel === panel));
    }
    const root = document.createElement('div');
    body.replaceChildren(root);
    body.scrollTop = 0;
    status.textContent = 'Загружаю данные…';
    try {
      await panels[panel](root, signal, vacanciesById, vid);
      if (!signal.aborted) status.textContent = '';
    } catch (error) {
      if (signal.aborted) return;
      root.replaceChildren();
      status.textContent = 'Не удалось загрузить данные. Проверьте локальный сервер и нажмите «Обновить».';
      console.error('Обзор поиска:', error);
    }
  }

  if (offline) {
    // Сравнение и разделение работают по текущему срезу, без запроса к serve.
    selected = 'duplicates';
    dialog.querySelector('.insight-nav').hidden = true;
    dialog.querySelector('#insights-title').textContent = open.textContent = 'Дубли';
  }
  open.hidden = false;
  open.addEventListener('click', () => {
    dialog.showModal();
    load(selected);
  });
  document.addEventListener('click', event => {
    const target = event.target.closest('[data-overview]');
    if (!target) return;
    dialog.showModal();
    load(target.dataset.overview, target.dataset.id);
  });
  for (const button of buttons) {
    button.addEventListener('click', () => {
      if (button.dataset.panel !== selected) load(button.dataset.panel);
    });
  }
  refresh.addEventListener('click', () => load(selected, body.querySelector('#history-id')?.value.trim()));
  dialog.querySelector('#insights-close').addEventListener('click', () => {
    if (canLeave()) dialog.close();
  });
  dialog.addEventListener('cancel', event => {
    if (!canLeave()) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    request?.abort();
    body.replaceChildren();
  });
  dialog.addEventListener('review-resolved', onResolved);
}
