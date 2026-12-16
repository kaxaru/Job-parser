/* Анализ пробелов в навыках (IDEA.10) — панель «Обзор поиска»: для выбранного направления
   показывает, сколько дополнительных вакансий откроется, если добавить каждый навык в ядро
   профиля.

   КРИТЕРИЙ — тот же, что у кнопки «По резюме» (`resume.js::resumeRemoteOk` и
   `resumeStackOk`, общие с `matchesResume`): вакансия доступна, если проходит ЖЁСТКИЙ
   фильтр профиля — удалёнка и хотя бы один навык ядра. «Стало доступно» — вакансия
   выбранного направления, которая сейчас фильтр НЕ проходит, но прошла бы, если добавить
   навык в ядро. Расчёт гипотетический:
   `RESUME_CORE` и `resume_profile.json` не меняются, на диск ничего не пишется.

   ДУБЛИ. Срез — ОДИН: уже загруженная карта `V_MAP`, без запросов и без `feed-desc.js`.
   Кросс-портальные копии схлопнуты при сборе (`hrwork/domain/dedup.py::dedup_cross_source`),
   поэтому одна вакансия не приходит дважды с разных порталов. Повторные публикации внутри
   одного портала остаются отдельными карточками, как и в ленте (их смысловое слияние — IDEA.9).
   В расчёте вакансия учитывается один раз на навык (Set по id) и один раз в объединении:
   «все навыки из таблицы вместе» — это union, а не сумма строк, потому что одна вакансия
   может ждать сразу нескольких навыков.

   ПРОИЗВОДИТЕЛЬНОСТЬ. Открытие делает два прохода (направления + выбранное), переключение —
   один; на навык срез не перебирается вовсе. Замер 16.12.2026 на 165 437 карточках (Node 24,
   тот же V8): 97 мс на список направлений и 104 мс на самое многолюдное направление
   («Разработчик», 32k карточек). Кэш моделей по направлению делает повторный выбор
   мгновенным. Сеть, `feed-desc.js` и файл профиля не читаются.
   `await` перед первым проходом даёт диалогу нарисовать «Загружаю данные…»: панель не
   выглядит зависшей, хотя сеть здесь не участвует вовсе. */

import { resumeProfile, resumeRemoteOk, resumeStackOk } from './resume.js';

export const SKILL_ROWS = 12;
const NON_IT_ROLE = 'Не-IT';
const TITLE = 'Пробелы в навыках';
const CRITERION = 'Фильтр «По резюме» оставляет удалённые вакансии хотя бы с одним основным навыком. '
  + 'Таблица показывает, сколько ещё вакансий пройдёт фильтр при добавлении одного навыка. Профиль не меняется.';
const DEDUP_NOTE = 'Внутри направления учитываем группу один раз. Отделённые вручную публикации считаются отдельно.';
const NO_DIRECTIONS = 'В этом срезе нет удалённых IT-вакансий, отсеянных по навыкам.';
const NO_SKILLS = 'У недоступных вакансий не указан стек — добавить в профиль нечего.';

function eachCard(vacanciesById, remoteRequired, visit) {
  if (!vacanciesById || typeof vacanciesById !== 'object') return;
  for (const id in vacanciesById) {
    const v = vacanciesById[id];
    if (!v || typeof v !== 'object') continue;
    if (!v._duplicate) {
      visit(v, id);
      continue;
    }
    // У разных порталов могут отличаться роли и формат. Внутри роли собираем
    // только навыки подходящих по формату копий, даже если старшая — офисная.
    const ids = v._duplicate.ids;
    const first = ids.find(key => vacanciesById[key]?.role === v.role);
    if (id !== first) continue;
    const techs = [];
    let eligible = false;
    for (const key of ids) {
      const copy = vacanciesById[key];
      if (copy?.role !== v.role || !resumeRemoteOk(copy, remoteRequired)) continue;
      eligible = true;
      if (copy.techs) techs.push(...copy.techs);
    }
    visit({ role: v.role, remote_any: eligible, techs }, id);
  }
}

function coreSetOf(core) {
  return core instanceof Set ? core : new Set(Array.isArray(core) ? core : []);
}

function roleOrder(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

/* Направления для селектора. Показываются только роли, где есть что открывать (`gap > 0`);
   «Не-IT» — не направление поиска работы, а мусорный бак классификатора, поэтому в списке
   его нет (в ленте он тоже отдельным чипом «не-IT»). Порядок: сначала направления, где
   профиль уже проходит фильтр у БОЛЬШЕГО числа вакансий, — это ближайшие к профилю ниши;
   при равенстве — где больше пробел, дальше по имени. */
export function skillDirections(vacanciesById, { core = null, requireRemote = null } = {}) {
  const profile = core == null || requireRemote == null ? resumeProfile() : null;
  const coreSet = coreSetOf(core ?? profile.core);
  const remoteRequired = requireRemote ?? profile.requireRemote;
  const byRole = new Map();

  eachCard(vacanciesById, remoteRequired, (v) => {
    const role = typeof v.role === 'string' ? v.role : '';
    if (!role || role === NON_IT_ROLE) return;
    let row = byRole.get(role);
    if (!row) {
      row = { role, total: 0, available: 0, gap: 0 };
      byRole.set(role, row);
    }
    row.total += 1;
    if (!resumeRemoteOk(v, remoteRequired)) return;
    if (resumeStackOk(v, coreSet)) row.available += 1;
    else row.gap += 1;
  });

  return [...byRole.values()]
    .filter(row => row.gap > 0)
    .sort((a, b) => b.available - a.available
      || b.gap - a.gap
      || roleOrder(a.role, b.role));
}

/* Чистая модель одного направления. `core` — массив или Set (Set быстрее на 165k);
   `limit` — сколько навыков показать (модель считает все, чтобы честно ответить
   «показаны первые N из M»). `union` — уникальные вакансии, которые откроет ЛЮБОЙ навык
   из таблицы; сумма `count` по строкам больше union, и это ожидаемо. */
export function skillGaps(vacanciesById, {
  role = '', core = null, requireRemote = null, limit = SKILL_ROWS,
} = {}) {
  const profile = core == null || requireRemote == null ? resumeProfile() : null;
  const coreSet = coreSetOf(core ?? profile.core);
  const remoteRequired = requireRemote ?? profile.requireRemote;
  const bySkill = new Map();
  let gap = 0;
  let total = 0;
  let available = 0;

  if (role) {
    eachCard(vacanciesById, remoteRequired, (v, id) => {
      if (v.role !== role) return;
      total += 1;
      if (!resumeRemoteOk(v, remoteRequired)) return;
      if (resumeStackOk(v, coreSet)) {
        available += 1;
        return;
      }
      gap++; // У V_MAP уже один ключ на вакансию.
      /* Набор id на навык снимает и дубль навыка в карточке, и повторный учёт вакансии:
         `Set.add` идемпотентен, поэтому второй проход по тому же techs ничего не добавит. */
      for (const skill of Array.isArray(v.techs) ? v.techs : []) {
        if (typeof skill !== 'string' || !skill || coreSet.has(skill)) continue;
        let ids = bySkill.get(skill);
        if (!ids) {
          ids = new Set();
          bySkill.set(skill, ids);
        }
        ids.add(id);
      }
    });
  }

  const ranked = [...bySkill]
    .map(([skill, ids]) => ({ skill, count: ids.size }))
    .sort((a, b) => b.count - a.count || roleOrder(a.skill, b.skill));
  const maxRows = Number.isInteger(limit) && limit >= 0 ? limit : SKILL_ROWS;
  const skills = ranked.slice(0, maxRows);
  const open = new Set();
  for (const row of skills) {
    for (const id of bySkill.get(row.skill)) open.add(id);
  }

  return {
    role,
    total,
    available,
    gap,
    considered: ranked.length,
    truncated: ranked.length > skills.length,
    limit: maxRows,
    skills,
    union: open.size,
  };
}

function node(tag, className = '', text = null) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== null) el.textContent = text;
  return el;
}

function fmtNum(value) {
  return Number(value).toLocaleString('ru-RU');
}

function statsGrid(model) {
  const grid = node('div', 'insight-grid');
  const cells = [
    [model.total, 'вакансий в направлении'],
    [model.available, 'уже доступно по профилю'],
    [model.gap, 'удалённых вакансий без совпадений'],
  ];
  for (const [value, label] of cells) {
    const box = node('div', 'insight-stat');
    box.appendChild(node('strong', '', fmtNum(value)));
    box.appendChild(node('span', '', label));
    grid.appendChild(box);
  }
  return grid;
}

function skillsTable(model) {
  const scroll = node('div', 'insight-scroll');
  const table = node('table', 'skills-table');
  const head = node('thead');
  const headRow = node('tr');
  for (const title of ['Навык', 'Дополнительно вакансий', 'Доля недоступных']) {
    headRow.appendChild(node('th', '', title));
  }
  head.appendChild(headRow);
  table.appendChild(head);

  const body = node('tbody');
  for (const row of model.skills) {
    const tr = node('tr');
    const share = model.gap ? `${Math.round((100 * row.count) / model.gap)}%` : '—';
    tr.appendChild(node('td', 'skills-skill', row.skill));
    tr.appendChild(node('td', 'skills-count', fmtNum(row.count)));
    tr.appendChild(node('td', 'skills-share', share));
    body.appendChild(tr);
  }
  table.appendChild(body);
  scroll.appendChild(table);
  return scroll;
}

function overlapNote(model) {
  const parts = [];
  if (model.truncated) {
    parts.push(`Показаны ${model.skills.length} навыков из ${model.considered}.`);
  }
  parts.push(`Всего дополнительных вакансий: ${fmtNum(model.union)}. `
    + 'Одна вакансия может попасть в несколько строк, но в итоге учитывается один раз.');
  return node('p', 'insight-note skills-overlap', parts.join(' '));
}

function dedupNote() {
  return node('p', 'insight-note skills-dedup', DEDUP_NOTE);
}

/* Точка входа панели: `root` — пустой div общего диалога, `signal` — AbortSignal загрузки,
   `vacanciesById` — уже собранная карта V_MAP из main.js (без повторной индексации
   VACANCIES). Сеть не используется: всё считается по загруженному срезу.
   Возвращает модель выбранного направления (для отладки/тестов); разметку кладёт в root. */
export async function renderSkills(root, signal, vacanciesById) {
  if (signal?.aborted) return null;
  const profile = resumeProfile();
  const core = new Set(profile.core);
  const options = { core, requireRemote: profile.requireRemote };
  /* Даём диалогу показать статус загрузки перед синхронным проходом по 165k. */
  await new Promise(resolve => setTimeout(resolve, 0));
  if (signal?.aborted) return null;

  const directions = skillDirections(vacanciesById, options);
  root.replaceChildren();
  if (!directions.length) {
    root.appendChild(node('h3', '', TITLE));
    root.appendChild(node('p', 'insight-note skills-empty', NO_DIRECTIONS));
    return null;
  }

  const label = node('label', '', 'Направление');
  label.htmlFor = 'skills-role';
  const select = node('select');
  select.id = 'skills-role';
  for (const direction of directions) {
    const option = node('option', '',
      `${direction.role} · доступно ${fmtNum(direction.available)}, `
      + `недоступно ${fmtNum(direction.gap)}`);
    option.value = direction.role;
    option.selected = direction.role === directions[0].role;
    select.appendChild(option);
  }
  select.value = directions[0].role;

  const controls = node('div', 'insight-actions skills-controls');
  controls.appendChild(label);
  controls.appendChild(select);

  const body = node('div', 'skills-body');
  const models = new Map();
  const draw = () => {
    const role = select.value;
    let model = models.get(role);
    if (!model) {
      model = skillGaps(vacanciesById, { ...options, role });
      models.set(role, model);
    }
    const parts = [statsGrid(model)];
    if (!model.skills.length) {
      parts.push(node('p', 'insight-note skills-empty', NO_SKILLS));
    } else {
      parts.push(skillsTable(model));
      parts.push(overlapNote(model));
    }
    body.replaceChildren(...parts);
    return model;
  };

  select.addEventListener('change', () => {
    if (signal?.aborted) return;
    draw();
  });

  root.appendChild(node('h3', '', TITLE));
  root.appendChild(node('p', 'insight-note skills-criterion', CRITERION));
  root.appendChild(controls);
  root.appendChild(body);
  root.appendChild(dedupNote());
  const initial = draw();
  return initial;
}
