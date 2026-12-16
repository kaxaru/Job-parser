/* IDEA.8: аналитика эффективности резюме. Проверяем:
   - общий период и зрелость откликов (как в model.js::abCompare);
   - раздельные исходы: ответ / приглашение / рассматривается / отказ / без ответа;
   - сравнение ТОЛЬКО в сегментах «роль · опыт · график», где откликались два профиля;
   - выборку, предупреждение о малой выборке и отсутствие вывода о победителе;
   - дедупликацию журнала по (профиль, вакансия) до раннего отклика;
   - отсутствующую мету призраков (вне выдачи / _synthetic) — в итогах, но не в сегментах;
   - сеть: ровно четыре существующих GET, AbortSignal, проброс ошибок без порчи root;
   - экранирование чужих подписей. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import {
  classifyOutcome, renderAnalytics, renderAnalyticsHtml, resumeAnalytics,
} from '../../src/feed/analytics.js';

const NOW = Date.parse('2026-09-24T12:00:00Z');   /* зрелость 3 дн -> граница 21.09 12:00Z */
const TZ = 'Europe/Samara';
const ACCOUNTS = [{ code: 'main', label: 'основной' }, { code: 'acc2', label: 'Резюме B' }];

/* Фабрики входа: поля карточки, которые читает аналитика. */
const row = (id, account, ts) => ({ id, account, ts });
const vac = (role, exp_id, exp, schedule) => ({ role, exp_id, exp, schedule });

function scenarioModel() {
  const vacanciesById = {
    v1: vac('Backend', 'between1And3', '1–3 года', 'remote'),
    v2: vac('Backend', 'between1And3', '1–3 года', 'remote'),
    a0: vac('Backend', 'between1And3', '1–3 года', 'remote'),
    a3: vac('Backend', 'between1And3', '1–3 года', 'remote'),
    v3: vac('Аналитик', 'between3And6', '3–6 лет', 'fullDay'),
    v4: vac('Frontend', 'moreThan6', '6+ лет', 'fullDay'),
    a2: vac('DevOps', 'moreThan6', '6+ лет', 'flexible'),
  };
  const applied = [
    row('m-old', 'main', '2026-09-10T08:00:00Z'),       /* до общего старта */
    row('v1', 'main', '2026-09-16T10:00:00Z'),
    row('v1', 'main', '2026-09-17T10:00:00Z'),           /* дубль позже — не считается */
    row('v2', 'main', '2026-09-17T11:00:00Z'),
    row('v3', 'main', '2026-09-18T11:00:00Z'),
    row('v4', 'main', '2026-09-19T11:00:00Z'),
    row('ghost', 'main', '2026-09-20T11:00:00Z'),        /* нет в VACANCIES */
    row('m-new', 'main', '2026-09-23T10:00:00Z'),        /* моложе 3 дн */
    row('a0', 'acc2', '2026-09-15T10:00:00Z'),           /* старт младшего профиля */
    row('v1', 'acc2', '2026-09-16T11:00:00Z'),
    row('v2', 'acc2', '2026-09-18T10:00:00Z'),
    row('a2', 'acc2', '2026-09-19T10:00:00Z'),
    row('a3', 'acc2', '2026-09-20T10:00:00Z'),
  ];
  const statuses = {
    v1: { main: 'INTERVIEW', acc2: 'DISCARD' },
    v2: { main: 'CONSIDER', acc2: 'RESPONSE' },
    v4: { main: 'DISCARD' },
    ghost: { main: 'INVITATION' },
    a2: { acc2: 'DISCARD' },
    a3: { acc2: 'CONSIDER' },
  };
  const replies = {
    v2: { acc2: true },
    a3: { acc2: true },   /* CONSIDER важнее факта ответа */
  };
  return resumeAnalytics({
    accounts: ACCOUNTS, applied, statuses, replies, vacanciesById, nowMs: NOW,
  });
}

describe('classifyOutcome — один исход на отклик', () => {
  it('отказ по статусу сильнее факта ответа работодателя', () => {
    assert.equal(classifyOutcome('DISCARD', true), 'rejected');
  });
  it('INVITATION — приглашение', () => {
    assert.equal(classifyOutcome('INVITATION', null), 'invited');
  });
  it('INTERVIEW — приглашение', () => {
    assert.equal(classifyOutcome('INTERVIEW', null), 'invited');
  });
  it('CONSIDER — отдельное «рассматривается», даже если работодатель ответил', () => {
    assert.equal(classifyOutcome('CONSIDER', true), 'considering');
  });
  it('RESPONSE + ответ работодателя в /api/replies — ответ', () => {
    assert.equal(classifyOutcome('RESPONSE', true), 'answered');
  });
  it('RESPONSE без ответа работодателя — без ответа', () => {
    assert.equal(classifyOutcome('RESPONSE', false), 'quiet');
  });
  it('флага ответа нет — без ответа', () => {
    assert.equal(classifyOutcome(undefined, false), 'quiet');
  });
  it('наш собственный отказ (DISCARD_BY_APPLICANT) — не отказ работодателя', () => {
    assert.equal(classifyOutcome('DISCARD_BY_APPLICANT', null), 'quiet');
  });
});

describe('resumeAnalytics — профили за общий период', () => {
  it('общий период: от первого отклика младшего профиля до «старше 3 дней»', () => {
    const m = scenarioModel();
    assert.deepEqual(m.period, {
      fromMs: Date.parse('2026-09-15T10:00:00Z'),
      toMs: Date.parse('2026-09-21T12:00:00Z'),
    });
    assert.equal(m.reason, '');
    assert.equal(m.matureDays, 3);
    assert.deepEqual(m.profiles, [
      { code: 'main', label: 'основной' },
      { code: 'acc2', label: 'Резюме B' },
    ]);
  });

  it('итоги разделяют ответ, приглашение, рассматривается, отказ и без ответа', () => {
    const m = scenarioModel();
    assert.deepEqual(m.totals, {
      main: { applied: 5, answered: 0, invited: 2, considering: 1, rejected: 1, quiet: 1 },
      acc2: { applied: 5, answered: 1, invited: 0, considering: 1, rejected: 2, quiet: 1 },
    });
    assert.equal(m.thin, true);
  });

  it('в сравнение идут только сегменты, где откликались два профиля', () => {
    const m = scenarioModel();
    assert.deepEqual(m.segments, [{
      key: '["Backend","between1And3","remote"]',
      role: 'Backend', roleLabel: 'Backend',
      expId: 'between1And3', expLabel: '1–3 года',
      schedule: 'remote', scheduleLabel: 'Удалённо',
      rows: {
        main: { applied: 2, answered: 0, invited: 1, considering: 1, rejected: 0, quiet: 0 },
        acc2: { applied: 4, answered: 1, invited: 0, considering: 1, rejected: 1, quiet: 1 },
      },
    }]);
    assert.deepEqual(m.unpaired, { count: 3, applied: { main: 2, acc2: 1 } });
  });

  it('призрак вне выдачи учтён в итогах и в отдельном блоке, но не в сегментах', () => {
    const m = scenarioModel();
    assert.deepEqual(m.ghost, {
      main: { applied: 1, answered: 0, invited: 1, considering: 0, rejected: 0, quiet: 0 },
    });
    assert.equal(m.totals.main.applied, 5);
    assert.equal(m.segments[0].rows.main.applied, 2);
    assert.equal(m.segments[0].rows.main.applied + m.unpaired.applied.main
      + m.ghost.main.applied, m.totals.main.applied);
  });

  it('дубли журнала схлопываются по самому раннему отклику, а не считаются дважды', () => {
    const m = scenarioModel();
    assert.deepEqual(m.duplicates, { main: 1 });
    assert.deepEqual(m.undated, {});
  });
});

describe('resumeAnalytics — дедупликация и отсутствующая мета', () => {
  it('ранний ts на (профиль, вакансия) побеждает независимо от порядка строк', () => {
    const m = resumeAnalytics({
      accounts: ACCOUNTS,
      applied: [
        row('x', 'main', '2026-09-18T10:00:00Z'),
        row('x', 'main', '2026-09-16T10:00:00Z'),   /* ранний — в середине списка */
        row('x', 'main', '2026-09-17T10:00:00Z'),
        row('x', 'acc2', '2026-09-16T10:00:00Z'),
        row('u', 'acc2', 'not-a-date'),             /* без даты — не в периоде */
      ],
      statuses: { x: { main: 'DISCARD', acc2: 'INVITATION' } },
      replies: {},
      vacanciesById: { x: vac('Backend', 'between1And3', '1–3 года', 'remote') },
      nowMs: NOW,
    });
    assert.deepEqual(m.period, {
      fromMs: Date.parse('2026-09-16T10:00:00Z'),
      toMs: Date.parse('2026-09-21T12:00:00Z'),
    });
    assert.deepEqual(m.totals, {
      main: { applied: 1, answered: 0, invited: 0, considering: 0, rejected: 1, quiet: 0 },
      acc2: { applied: 1, answered: 0, invited: 1, considering: 0, rejected: 0, quiet: 0 },
    });
    assert.deepEqual(m.duplicates, { main: 2 });
    assert.deepEqual(m.undated, { acc2: 1 });
    assert.equal(m.segments[0].rows.acc2.invited, 1);
  });

  it('синтетический призрак и вакансия вне карты не сегментируются', () => {
    const m = resumeAnalytics({
      accounts: [{ code: 'main', label: 'основной' }],
      applied: [
        row('g1', 'main', '2026-09-16T10:00:00Z'),
        { id: 'g2', ts: '2026-09-17T10:00:00Z' },   /* легаси-строка без account -> main */
      ],
      statuses: { g1: { main: 'INVITATION' }, g2: { main: 'DISCARD' } },
      replies: {},
      vacanciesById: {
        g1: { _synthetic: true, role: '', exp_id: '', exp: '', schedule: '' },
      },
      nowMs: NOW,
    });
    assert.deepEqual(m.totals.main, {
      applied: 2, answered: 0, invited: 1, considering: 0, rejected: 1, quiet: 0,
    });
    assert.deepEqual(m.ghost.main, {
      applied: 2, answered: 0, invited: 1, considering: 0, rejected: 1, quiet: 0,
    });
    assert.deepEqual(Object.keys(m.ghost), ['main']);
    assert.deepEqual(m.segments, []);
    assert.deepEqual(m.unpaired, { count: 0, applied: {} });
  });

  it('реальная карточка без грейда остаётся сегментом «Не указан»', () => {
    const m = resumeAnalytics({
      accounts: ACCOUNTS,
      applied: [
        row('e1', 'main', '2026-09-16T10:00:00Z'),
        row('e2', 'acc2', '2026-09-16T10:00:00Z'),
      ],
      statuses: { e1: { main: 'CONSIDER' }, e2: { acc2: 'DISCARD' } },
      replies: {},
      vacanciesById: {
        e1: vac('Backend', '', '', 'remote'),
        e2: vac('Backend', '', '', 'remote'),
      },
      nowMs: NOW,
    });
    assert.deepEqual(m.ghost, {});
    assert.deepEqual(m.segments, [{
      key: '["Backend","","remote"]',
      role: 'Backend', roleLabel: 'Backend',
      expId: '', expLabel: 'Не указан',
      schedule: 'remote', scheduleLabel: 'Удалённо',
      rows: {
        main: { applied: 1, answered: 0, invited: 0, considering: 1, rejected: 0, quiet: 0 },
        acc2: { applied: 1, answered: 0, invited: 0, considering: 0, rejected: 1, quiet: 0 },
      },
    }]);
  });
});

describe('resumeAnalytics — границы общего периода', () => {
  it('нет откликов с датой — периода нет', () => {
    const m = resumeAnalytics({
      accounts: ACCOUNTS,
      applied: [row('bad', 'main', 'вчера')],
      statuses: {}, replies: {}, vacanciesById: {}, nowMs: NOW,
    });
    assert.equal(m.period, null);
    assert.equal(m.reason, 'no-data');
    assert.deepEqual(m.totals.main, {
      applied: 0, answered: 0, invited: 0, considering: 0, rejected: 0, quiet: 0,
    });
    assert.deepEqual(m.undated, { main: 1 });
    assert.equal(m.thin, false);
  });

  it('младший профиль начал меньше 3 дней назад — общего зрелого окна нет', () => {
    const m = resumeAnalytics({
      accounts: ACCOUNTS,
      applied: [
        row('m1', 'main', '2026-09-16T10:00:00Z'),
        row('a1', 'acc2', '2026-09-22T10:00:00Z'),
      ],
      statuses: {}, replies: {}, vacanciesById: {}, nowMs: NOW,
    });
    assert.equal(m.period, null);
    assert.equal(m.reason, 'empty-window');
    assert.deepEqual(m.totals, {
      main: { applied: 0, answered: 0, invited: 0, considering: 0, rejected: 0, quiet: 0 },
      acc2: { applied: 0, answered: 0, invited: 0, considering: 0, rejected: 0, quiet: 0 },
    });
    assert.deepEqual(m.segments, []);
  });

  it('один профиль — итоги за его период без сравнения; все его сегменты вне сравнения', () => {
    const m = resumeAnalytics({
      accounts: [{ code: 'main', label: 'основной' }],
      applied: [row('x', 'main', '2026-09-16T10:00:00Z')],
      statuses: { x: { main: 'INVITATION' } },
      replies: {},
      vacanciesById: { x: vac('Backend', 'between1And3', '1–3 года', 'remote') },
      nowMs: NOW,
    });
    assert.deepEqual(m.period, {
      fromMs: Date.parse('2026-09-16T10:00:00Z'),
      toMs: Date.parse('2026-09-21T12:00:00Z'),
    });
    assert.deepEqual(m.totals.main, {
      applied: 1, answered: 0, invited: 1, considering: 0, rejected: 0, quiet: 0,
    });
    assert.deepEqual(m.segments, []);
    assert.deepEqual(m.unpaired, { count: 1, applied: { main: 1 } });
    assert.equal(m.thin, true);
  });

  it('аккаунт из журнала, которого нет в /api/accounts, не теряет отклики', () => {
    const m = resumeAnalytics({
      accounts: [{ code: 'main', label: 'основной' }],
      applied: [
        row('x', 'main', '2026-09-16T10:00:00Z'),
        row('y', 'old', '2026-09-16T10:00:00Z'),
      ],
      statuses: { y: { old: 'RESPONSE' } },
      replies: {},
      vacanciesById: {},
      nowMs: NOW,
    });
    assert.deepEqual(m.profiles, [
      { code: 'main', label: 'основной' },
      { code: 'old', label: 'old' },
    ]);
    assert.deepEqual(m.totals.old, {
      applied: 1, answered: 0, invited: 0, considering: 0, rejected: 0, quiet: 1,
    });
  });
});

describe('renderAnalyticsHtml — разметка панели', () => {
  it('рисует период, выборку, раздельные исходы и только сопоставимые сегменты', () => {
    const html = renderAnalyticsHtml(scenarioModel(), { tz: TZ });
    assert.ok(html.includes('<h3>Эффективность резюме</h3>'));
    assert.ok(html.includes('<div class="analytics-period">'));
    assert.ok(html.includes('<strong>15.09.2026 — 21.09.2026</strong>'));
    assert.ok(html.includes('отклики старше 3 дн'));
    assert.ok(html.includes('class="analytics-profiles"'));
    assert.ok(html.includes('data-profile="main"'));
    assert.ok(html.includes('data-profile="acc2"'));
    assert.ok(html.includes('data-outcome="answered" title="Ответы"><span>Ответы</span><strong>0</strong>'));
    assert.ok(html.includes('data-outcome="invited" title="Приглашения"><span>Приглаш.</span><strong>2</strong>'));
    const header = '<tr><th>Профиль</th><th class="num">Откликов (N)</th>'
      + '<th class="num">Ответы</th><th class="num">Приглашения</th>'
      + '<th class="num">Рассматривается</th><th class="num">Отказы</th>'
      + '<th class="num">Без ответа</th></tr>';
    assert.ok(html.includes(header));
    /* В таблице сегментов профили идут после общего заголовка сегмента. */
    const rowMain = '<tr class="analytics-segment-row"><th colspan="7">Backend · 1–3 года · Удалённо</th></tr>'
      + '<tr data-profile="main"><td>основной</td><td class="num">2</td>'
      + '<td class="num">0 (0%)</td><td class="num">1 (50%)</td><td class="num">1 (50%)</td>'
      + '<td class="num">0 (0%)</td><td class="num">0 (0%)</td></tr>';
    const rowAcc2 = '<tr data-profile="acc2"><td>Резюме B</td><td class="num">4</td>'
      + '<td class="num">1 (25%)</td><td class="num">0 (0%)</td><td class="num">1 (25%)</td>'
      + '<td class="num">1 (25%)</td><td class="num">1 (25%)</td></tr>';
    assert.ok(html.includes('Мало данных: меньше 30 откликов у профиля — '
      + 'основной (5), Резюме B (5).'));
    /* Порядок строк — /api/accounts, а не «кто успешнее»: основной идёт первым. */
    assert.ok(html.includes(`<tbody>${rowMain}${rowAcc2}</tbody>`));
    assert.equal(html.includes('insight-good'), false);
  });

  it('одиночные сегменты, призраки и дубли показаны пояснениями, а не сравнением', () => {
    const html = renderAnalyticsHtml(scenarioModel(), { tz: TZ });
    assert.ok(html.includes('Сегментов только у одного профиля: 3 (откликов 3) — '
      + 'в сравнение не входят.'));
    assert.ok(html.includes('<h3>Вне выдачи (без метаданных)</h3>'));
    assert.ok(html.includes('<section class="analytics-secondary">'));
    assert.ok(html.includes('analytics-profile-muted"'));
    assert.ok(html.includes('data-outcome="invited" title="Приглашения"><span>Приглаш.</span><strong>1</strong>'));
    assert.ok(html.includes('Дубли журнала схлопнуты по самому раннему отклику на вакансию '
      + 'у профиля: основной — 1.'));
    assert.equal(html.includes('Frontend · 6+ лет · Офис'), false);
  });

  it('без периода объясняет причину и не рисует таблиц', () => {
    const noData = resumeAnalytics({
      accounts: ACCOUNTS, applied: [], statuses: {}, replies: {}, vacanciesById: {}, nowMs: NOW,
    });
    const htmlNoData = renderAnalyticsHtml(noData, { tz: TZ });
    assert.ok(htmlNoData.includes('Нет откликов с распознаваемой датой — '
      + 'общий период не определить.'));
    assert.equal(htmlNoData.includes('<table>'), false);

    const immature = resumeAnalytics({
      accounts: ACCOUNTS,
      applied: [
        row('m1', 'main', '2026-09-16T10:00:00Z'),
        row('a1', 'acc2', '2026-09-22T10:00:00Z'),
      ],
      statuses: {}, replies: {}, vacanciesById: {}, nowMs: NOW,
    });
    const htmlImmature = renderAnalyticsHtml(immature, { tz: TZ });
    assert.ok(htmlImmature.includes('Общий период ещё не набрался: отклики моложе 3 дн '
      + 'не считаются зрелыми'));
  });

  it('один профиль — поясняет отсутствие сравнения', () => {
    const m = resumeAnalytics({
      accounts: [{ code: 'main', label: 'основной' }],
      applied: [row('x', 'main', '2026-09-16T10:00:00Z')],
      statuses: { x: { main: 'CONSIDER' } },
      replies: {},
      vacanciesById: { x: vac('Backend', 'between1And3', '1–3 года', 'remote') },
      nowMs: NOW,
    });
    const html = renderAnalyticsHtml(m, { tz: TZ });
    assert.ok(html.includes('В ленте один профиль — показаны его итоги за период, '
      + 'сравнения нет.'));
    assert.ok(html.includes('Сопоставимых сегментов нет'));
  });

  it('экранирует подписи профилей, роли и опыта из данных', () => {
    const m = resumeAnalytics({
      accounts: [
        { code: 'main', label: '<img src=x onerror=1>' },
        { code: 'acc2', label: 'B "quoted"' },
      ],
      applied: [
        row('x', 'main', '2026-09-16T10:00:00Z'),
        row('x', 'acc2', '2026-09-16T10:00:00Z'),
      ],
      statuses: {}, replies: {},
      vacanciesById: {
        x: { role: '<script>alert(1)</script>', exp_id: 'e', exp: '1<2', schedule: 'remote' },
      },
      nowMs: NOW,
    });
    const html = renderAnalyticsHtml(m, { tz: TZ });
    assert.equal(html.includes('<img'), false);
    assert.equal(html.includes('<script>'), false);
    assert.ok(html.includes('&lt;img src=x onerror=1&gt;'));
    assert.ok(html.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
    assert.ok(html.includes('1&lt;2'));
  });
});

describe('renderAnalytics — загрузка и ошибки', () => {
  const payloads = () => ({
    'api/accounts': ACCOUNTS,
    'api/applied': [
      row('v1', 'main', '2026-09-16T10:00:00Z'),
      row('v1', 'acc2', '2026-09-16T10:00:00Z'),
    ],
    'api/statuses': { v1: { main: 'INVITATION', acc2: 'DISCARD' } },
    'api/replies': {},
  });
  const vacanciesById = {
    v1: vac('Backend', 'between1And3', '1–3 года', 'remote'),
  };
  const reply = body => ({ ok: true, status: 200, json: async () => body });

  async function withFetch(fetchImpl, run) {
    const prev = globalThis.fetch;
    globalThis.fetch = fetchImpl;
    try {
      return await run();
    } finally {
      globalThis.fetch = prev;
    }
  }

  it('тянет ровно четыре существующих GET с одним AbortSignal и рисует root', async () => {
    const calls = [];
    const data = payloads();
    const controller = new AbortController();
    const root = { innerHTML: 'старое' };
    await withFetch(async (url, options) => {
      calls.push({ url, options });
      if (!Object.prototype.hasOwnProperty.call(data, url)) {
        throw new Error(`лишний запрос: ${url}`);
      }
      return reply(data[url]);
    }, async () => {
      await renderAnalytics(root, controller.signal, vacanciesById);
    });
    assert.deepEqual(calls.map(c => c.url),
      ['api/accounts', 'api/applied', 'api/statuses', 'api/replies']);
    assert.equal(calls.every(c => c.options.signal === controller.signal), true);
    assert.equal(root.innerHTML.includes('<th>Профиль</th>'
      + '<th class="num">Откликов (N)</th><th class="num">Ответы</th>'
      + '<th class="num">Приглашения</th><th class="num">Рассматривается</th>'
      + '<th class="num">Отказы</th><th class="num">Без ответа</th>'), true);
    assert.equal(root.innerHTML.includes(
      '<tbody><tr class="analytics-segment-row"><th colspan="7">Backend · 1–3 года · Удалённо</th></tr>'
      + '<tr data-profile="main"><td>основной</td><td class="num">1</td>'
      + '<td class="num">0 (0%)</td><td class="num">1 (100%)</td><td class="num">0 (0%)</td>'
      + '<td class="num">0 (0%)</td><td class="num">0 (0%)</td></tr>'
      + '<tr data-profile="acc2"><td>Резюме B</td><td class="num">1</td>'
      + '<td class="num">0 (0%)</td><td class="num">0 (0%)</td><td class="num">0 (0%)</td>'
      + '<td class="num">1 (100%)</td><td class="num">0 (0%)</td></tr></tbody>',
    ), true);
    assert.equal(root.innerHTML.includes('старое'), false);
  });

  it('HTTP-ошибка пробрасывается как Error, root остаётся пустым', async () => {
    const root = { innerHTML: '' };
    await withFetch(async url => (url === 'api/statuses'
      ? { ok: false, status: 503, json: async () => ({}) }
      : reply({})), async () => {
      await assert.rejects(
        renderAnalytics(root, new AbortController().signal, vacanciesById),
        /api\/statuses: HTTP 503/,
      );
    });
    assert.equal(root.innerHTML, '');
  });

  it('неожиданная форма ответа — Error, разметка не подменяется', async () => {
    const data = payloads();
    data['api/accounts'] = { code: 'main' };   /* должен быть массив */
    const root = { innerHTML: 'прежнее' };
    await withFetch(async url => reply(data[url]), async () => {
      await assert.rejects(
        renderAnalytics(root, new AbortController().signal, vacanciesById),
        /accounts: ожидается массив/,
      );
    });
    assert.equal(root.innerHTML, 'прежнее');
  });

  it('сетевой сбой и отмена запроса не глотаются', async () => {
    const root = { innerHTML: '' };
    const network = new TypeError('сервер недоступен');
    await withFetch(async () => { throw network; }, async () => {
      await assert.rejects(
        renderAnalytics(root, new AbortController().signal, vacanciesById),
        error => error === network,
      );
    });
    assert.equal(root.innerHTML, '');

    const aborted = new Error('aborted');
    aborted.name = 'AbortError';
    await withFetch(async () => { throw aborted; }, async () => {
      await assert.rejects(
        renderAnalytics(root, new AbortController().signal, vacanciesById),
        error => error === aborted,
      );
    });
    assert.equal(root.innerHTML, '');
  });
});
