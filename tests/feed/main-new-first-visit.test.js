/* IDEA.2, первый визит: базы ещё нет, поэтому «новыми» не объявляется вся выдача —
   только запоминается снимок для следующего запуска. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { installFeedDom } from './helpers/feed-dom.js';

const vacancy = id => ({
  id, name: `Вакансия ${id}`, employer: 'ООО Тест', city: 'Москва',
  url: `https://hh.ru/vacancy/${id}`, techs: [], role: 'Backend', exp_id: '',
  remote_any: false, source: 'hh', countries: [], status: null,
  needs_form: false, form_dead: false, chat: null, applied: null,
});

const dom = installFeedDom({ vacancies: [vacancy('a'), vacancy('b')] });
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));

describe('новые с прошлого визита — первый визит', () => {
  it('без прошлого снимка новых нет, группа скрыта', () => {
    assert.equal(dom.newGroup.hidden, true);
    assert.equal(dom.element('new-count').textContent, '0');
    assert.equal(dom.counterText, 'Показано 2 из 2');
  });

  it('текущий снимок сохранён как база следующего визита', () => {
    assert.deepEqual(JSON.parse(dom.storage.get('feed.seen.v1')).sort(), ['a', 'b']);
  });
});
