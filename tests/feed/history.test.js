import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { historyHTML } from '../../src/feed/history.js';

const at = '2026-12-16T10:00:00+00:00';
const baseline = {
  available: true, id: 'hh_123', source: 'hh', first_seen: at, last_seen: at,
  seen_runs: 1, present: true, salary: null, techs: [], events: [],
};

describe('История вакансии', () => {
  it('показывает вилку в исходной валюте, даже если валюты в двух срезах разные', () => {
    const html = historyHTML({ ...baseline, events: [{
      at, kind: 'salary', from: { from: 2500, to: null, currency: 'USD' },
      to: { from: null, to: 300000, currency: 'RUR' },
    }] });
    assert.match(html.replaceAll('\u00a0', ' '), /Зарплата: от 2 500 \$\/мес → до 300 000 ₽\/мес/);
  });

  it('показывает возврат выше исчезновения, даже если вакансии нет в ленте', () => {
    const html = historyHTML({ ...baseline, events: [
      { at: '2026-12-13T10:00:00+00:00', kind: 'gone' }, { at, kind: 'back', gone_days: 3 },
    ] });
    assert.match(html, /Снова в выдаче · перерыв в днях: 3.*Не найдена в полном срезе/s);
  });

  it('отличает обновление даты на портале от возврата после исчезновения', () => {
    const html = historyHTML({ ...baseline, events: [
      { at, kind: 'republished', from: '2026-12-01T10:00:00+00:00', to: at },
    ] });
    assert.match(html, /Обновлена дата публикации:/);
    assert.doesNotMatch(html, /Снова в выдаче/);
  });

  it('экранирует название, id из поиска и изменения навыков', () => {
    const html = historyHTML({ ...baseline, id: '<a>', events: [
      { at, kind: 'requirements', added: ['<img>'], removed: ['R&D'] },
    ] }, { name: '<script>' });
    assert.match(html, /&lt;script&gt; · &lt;a&gt;/);
    assert.match(html, /Добавлены навыки: &lt;img&gt;<br>Убраны навыки: R&amp;D/);
  });

  it('ошибку чтения не выдаёт за начало наблюдений', () => {
    const html = historyHTML({ id: '1', available: false, error: 'unreadable' });
    assert.match(html, /Не удалось прочитать историю/);
    assert.doesNotMatch(html, /Наблюдений пока нет/);
  });
});
