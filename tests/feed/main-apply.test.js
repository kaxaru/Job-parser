/* Кнопка «Откликнуться в фоне» и идентификатор операции (P1.8).

   Таймаут сервера возвращает `unknown`, и повторный клик обязан спросить состояние
   ТОЙ ЖЕ операции: новый operation_id означал бы для сервера новую попытку и мог стать
   вторым откликом работодателю. Здесь проверяется именно проводка main.js -> marks.js.
   Бутстрап импортируется один раз на файл (у него синглтон Store). */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { FakeEl, installFeedDom } from './helpers/feed-dom.js';

const vacancy = id => ({
  id, name: `Вакансия ${id}`, employer: 'ООО Тест', city: 'Москва',
  url: `https://hh.ru/vacancy/${id}`, techs: [], role: 'Backend', exp_id: '',
  remote_any: false, source: 'hh', countries: [], status: null,
  needs_form: false, form_dead: false, chat: null, applied: null,
});

const dom = installFeedDom({
  vacancies: [vacancy('a'), vacancy('b')],
  savedMarks: {},
});
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));

const tick = () => new Promise(resolve => setTimeout(resolve, 0));

function clickApply(id) {
  const btn = new FakeEl('button');
  btn.dataset.id = id;
  btn.dataset.url = `https://hh.ru/vacancy/${id}`;
  const target = { closest: selector => (selector === '#m-apply' ? btn : null) };
  dom.element('modal-box').dispatch('click', { target });
  return btn;
}

function stubApply(response) {
  const bodies = [];
  globalThis.fetch = async (_url, opts) => {
    const body = JSON.parse(opts.body);
    bodies.push(body);
    return { ok: true, status: 200, json: async () => ({ ...response, operation_id: body.operation_id }) };
  };
  return bodies;
}

describe('кнопка отклика и operation_id (P1.8)', () => {
  it('после unknown повторяет тот же operation_id, а не создаёт новый', async () => {
    const bodies = stubApply({ status: 'unknown', letter: false });

    clickApply('a');
    await tick();
    assert.equal(bodies.length, 1);
    assert.ok(bodies[0].operation_id, 'клиент сгенерировал ключ операции');
    assert.equal(dom.element('m-apply-status').textContent.includes('исход неизвестен'), true);

    const btn = clickApply('a');
    await tick();
    assert.equal(bodies.length, 2);
    assert.equal(bodies[1].operation_id, bodies[0].operation_id);
    assert.equal(btn.disabled, false, 'кнопка доступна только чтобы запросить состояние');
  });

  it('applied выключает кнопку и показывает подпись отправленного отклика', async () => {
    stubApply({ status: 'applied', letter: false });

    const btn = clickApply('b');
    await tick();

    assert.equal(btn.disabled, true);
    assert.equal(dom.element('m-apply-status').textContent, '✅ Отклик отправлен');
  });
});
