/* Тесты marks-сервиса (src/feed/marks.js): pushServer обязан бросать и на
   HTTP-ошибке — fetch реджектится только на сетевом сбое, ответ 500 без
   проверки статуса давал бы ложный индикатор «✓ синхронизировано». */
import assert from 'node:assert/strict';
import { afterEach, describe, it } from 'node:test';

import {
  applyMarksPatch, applyVacancy, isEmptyMarksPatch, loadDescriptions, marksDiff, pushServer,
  rememberPendingMarks, restorePendingMarks,
} from '../../src/feed/marks.js';

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

describe('pushServer — POST изменений отметок на сервер', () => {
  /* Раньше тест был без единого утверждения — «не бросил» на 204. Про адрес, метод и тело
     не говорилось ничего, поэтому пустое тело, GET вместо POST или чужой путь оставляли
     его зелёным: отметки ✓/✕ молча не сохранялись бы, а индикатор показывал
     «синхронизировано» (аудит 09.08.2026). Путь ОТНОСИТЕЛЬНЫЙ ('api/marks', без ведущего
     слэша) — лента открывается и как file://, и с сервера, абсолютный путь сломал бы
     первое. Договор ручки — docs/api.md: POST /api/marks, патч {set, remove}, ответ 204.

     R2-P1.7: тело — только изменения этой вкладки. Полная карта стирала отказ, который в
     это время поставила соседняя вкладка. */
  it('резолвится при 2xx и шлёт POST на api/marks с патчем', async () => {
    const sent = {};
    globalThis.fetch = async (url, opts) => {
      sent.url = url;
      sent.method = opts.method;
      sent.body = JSON.parse(opts.body);
      return { ok: true, status: 204 };
    };
    await pushServer({ set: { 1: 'applied' }, remove: ['2'] });
    assert.equal(sent.url, 'api/marks');
    assert.equal(sent.method, 'POST');
    assert.deepEqual(sent.body, { set: { 1: 'applied' }, remove: ['2'] });
  });

  it('бросает при HTTP-ошибке', async () => {
    globalThis.fetch = async () => ({ ok: false, status: 500 });
    await assert.rejects(() => pushServer({ set: {}, remove: [] }), /HTTP 500/);
  });

  it('пробрасывает сетевой сбой', async () => {
    globalThis.fetch = async () => { throw new TypeError('network down'); };
    await assert.rejects(() => pushServer({ set: {}, remove: [] }), /network down/);
  });
});

/* R2-P1.7: соседняя вкладка отклонила другую вакансию. На сервер нельзя слать всю карту:
   её копия у нас старая, и отказ соседа исчез бы после reload. Считаем только отличие от
   серверной базы, снятие — отдельным списком. */
describe('marksDiff — только изменения этой вкладки', () => {
  it('не включает чужие и неизменённые метки', () => {
    assert.deepEqual(
      marksDiff({ 90: 'applied', 1: 'rejected' }, { 90: 'applied', 2: 'rejected' }),
      { set: { 1: 'rejected' }, remove: ['2'] },
    );
  });

  it('снятие приходит явным списком, а не отсутствием ключа', () => {
    assert.deepEqual(marksDiff({}, { 1: 'rejected' }), { set: {}, remove: ['1'] });
  });

  it('совпадающие карты дают пустой патч', () => {
    const patch = marksDiff({ 1: 'rejected' }, { 1: 'rejected' });
    assert.deepEqual(patch, { set: {}, remove: [] });
    assert.equal(isEmptyMarksPatch(patch), true);
  });

  it('патчи двух вкладок накладываются, не стирая отказ соседа', () => {
    /* R2-P1.7: обе вкладки загрузили карту с меткой крона 90 и не видят правку друг друга. */
    const disk = { 90: 'applied' };
    const tabA = { ...disk, 1: 'rejected' };
    const tabB = { ...disk, 2: 'rejected' };
    const afterA = applyMarksPatch(disk, marksDiff(tabA, disk));
    const afterB = applyMarksPatch(afterA, marksDiff(tabB, disk));
    assert.deepEqual(afterB, { 90: 'applied', 1: 'rejected', 2: 'rejected' });
  });
});

it('после F5 досылается только непринятый патч, а не устаревший снимок', t => {
  const original = globalThis.sessionStorage;
  t.after(() => {
    if (original === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = original;
  });
  const session = new Map();
  globalThis.sessionStorage = {
    getItem: key => session.get(key), setItem: (key, value) => session.set(key, value),
    removeItem: key => session.delete(key),
  };
  rememberPendingMarks({ set: { 2: 'rejected' }, remove: ['3'] });
  assert.deepEqual(restorePendingMarks({ 1: 'applied', 3: 'rejected' }),
    { 1: 'applied', 2: 'rejected' });
  rememberPendingMarks({ set: {}, remove: [] });
  assert.deepEqual(restorePendingMarks({ 1: 'applied' }), { 1: 'applied' });
});

describe('applyMarksPatch — база после успешной отправки', () => {
  it('накладывает отправленные изменения и снятия', () => {
    assert.deepEqual(
      applyMarksPatch({ 90: 'applied', 2: 'rejected' },
                      { set: { 1: 'rejected' }, remove: ['2'] }),
      { 90: 'applied', 1: 'rejected' },
    );
  });
});

/* Регрессия 01.08.2026: карточка-призрак (отклик на выпавшую из выдачи вакансию) не
   находилась поиском по компании — журнал получал пустого работодателя, потому что
   прямой клик в ленте его не отправлял. Работодатель фиксируется В МОМЕНТ КЛИКА:
   к моменту дренажа очереди спросить его будет уже не у кого. */
describe('applyVacancy — POST отклика в фоне', () => {
  function captureBody() {
    const sent = {};
    globalThis.fetch = async (_url, opts) => {
      sent.body = JSON.parse(opts.body);
      return { ok: true, status: 200, json: async () => ({ status: 'applied', letter: false }) };
    };
    return sent;
  }

  it('кладёт работодателя в тело запроса рядом с названием', async () => {
    const sent = captureBody();
    await applyVacancy('77', 'https://hh.ru/vacancy/77', 'письмо', 'Python Developer', 'Acme');
    assert.deepEqual(sent.body, {
      id: '77', url: 'https://hh.ru/vacancy/77', cover: 'письмо',
      name: 'Python Developer', employer: 'Acme',
    });
  });

  it('без работодателя шлёт пустую строку', async () => {
    const sent = captureBody();
    await applyVacancy('77', 'u', '', 'n');
    assert.equal(sent.body.employer, '');
  });

  it('шлёт стабильный operation_id, чтобы повтор после таймаута не стал вторым откликом', async () => {
    const sent = captureBody();
    await applyVacancy('77', 'u', '', 'n', '', 'op-42');
    assert.equal(sent.body.operation_id, 'op-42');
  });

  it('без operation_id не добавляет ключ: старый сервер работает как раньше', async () => {
    const sent = captureBody();
    await applyVacancy('77', 'u', '', 'n');
    assert.equal(Object.hasOwn(sent.body, 'operation_id'), false);
  });
});

/* Регрессия 08.08.2026: отвергнутый промис загрузки описаний кешировался НАВСЕГДА
   (`if (_descPromise) return _descPromise`), поэтому один обрыв при первом открытии
   модалки блокировал описания до F5 — каждая следующая карточка показывала
   «Не удалось загрузить описание», хотя сеть уже вернулась.

   Заглушка DOM: loadDescriptions грузит feed-desc.js тегом <script> (а не fetch — иначе
   не работало бы из file://), поэтому подменяем createElement/head и дёргаем onload/onerror. */
describe('loadDescriptions — ленивая загрузка описаний', () => {
  function stubDom(outcome) {
    const scripts = [];
    globalThis.window = {};
    globalThis.document = {
      createElement: () => {
        const s = {};
        scripts.push(s);
        return s;
      },
      head: {
        appendChild: s => {
          if (outcome() === 'ok') { globalThis.window.__DESC = { 1: '<p>ок</p>' }; s.onload(); }
          else { s.onerror(); }
        },
      },
    };
    return scripts;
  }

  it('добавляет версию сборки к запросу feed-desc.js', async () => {
    /* Версия приходит из шаблона (window.FEED_VERSION) — та же, что у feed.css/feed-data.js/
       feed.js. Без неё после пересборки браузер отдавал старый lazy-файл, и модалка
       показывала «Описание не собрано». Свежий экземпляр модуля: _descPromise кеширует
       успех и пережил бы соседние тесты. */
    const scripts = stubDom(() => 'ok');
    globalThis.window.FEED_VERSION = 1764800000;
    const fresh = await import('../../src/feed/marks.js?desc-version');
    await fresh.loadDescriptions();
    assert.equal(scripts[0].src, 'feed-desc.js?v=1764800000');
    delete globalThis.window;
    delete globalThis.document;
  });

  it('после сбоя следующая попытка грузит заново и отдаёт описания', async () => {
    let mode = 'fail';
    stubDom(() => mode);
    await assert.rejects(() => loadDescriptions(), /feed-desc\.js не загружен/);
    mode = 'ok';
    assert.deepEqual(await loadDescriptions(), { 1: '<p>ок</p>' });
    delete globalThis.window;
    delete globalThis.document;
  });
});
