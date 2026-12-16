/* R2-P2.3: в file:// статусы и чаты — снимок сборки, без /api/*. Молчаливый снимок
   основного профиля выглядел бы как данные второго, поэтому протокол file:// обязан
   показать явную пометку. На сервере (протокол http) строка остаётся скрытой. */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { installFeedDom } from './helpers/feed-dom.js';

const dom = installFeedDom({ vacancies: [] });
globalThis.location = { protocol: 'file:' };
await import('../../src/feed/main.js');
await new Promise(resolve => setTimeout(resolve, 10));

describe('офлайн-CRM в file:// (R2-P2.3)', () => {
  it('показывает, что статусы и чаты — снимок сборки', () => {
    const note = dom.element('offline-note');
    assert.equal(note.hidden, false);
    assert.match(note.textContent, /Офлайн-снимок/);
    assert.match(note.textContent, /статусы и чаты на момент сборки/);
    assert.match(note.textContent, /hh\.py serve/);
  });
});
