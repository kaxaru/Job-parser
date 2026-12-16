/* Unit tests for src/feed/health.js: render only, no DOM emulator needed beyond root.innerHTML. */
import assert from 'node:assert/strict';
import { afterEach, describe, it } from 'node:test';

import { renderHealth } from '../../src/feed/health.js';

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

function mockFetch(payload, { ok = true, status = 200 } = {}) {
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options });
    return { ok, status, json: async () => payload };
  };
  return calls;
}

function root() {
  return { innerHTML: '' };
}

const PAYLOAD = {
  schema: 1,
  generated_at: '2026-11-30T10:03:00+00:00',
  status: 'degraded',
  collected_at: 1770878400,
  cache_age_hours: 5.0,
  last_success: { finished_at: '2026-11-29T10:03:00+00:00', status: 'ok' },
  last_saved: { finished_at: '2026-11-30T10:03:00+00:00', status: 'degraded' },
  current: {
    status: 'degraded',
    started_at: '2026-11-30T10:00:00+00:00',
    finished_at: '2026-11-30T10:03:00+00:00',
    force: false,
    saved: true,
    total: 144360,
    cache_before: { collected_at: 1770000000, count: 144000 },
    degraded: ['hh'],
    sources: {
      hh: {
        status: 'degraded', fresh: 20976, prior: 20976, carried: 0, total: 20976,
        enriched: 260, duration_s: 123.4, error: 'Timeout 30s',
        described: 260, description_ratio: 0.0124,
      },
    },
    last_error: 'Timeout 30s',
  },
  description: {
    available: true, total: 100, described: 75, ratio: 0.75,
    by_source: { hh: { total: 100, described: 75, ratio: 0.75 } },
  },
  history: [{
    finished_at: '2026-11-29T10:03:00+00:00', status: 'ok', saved: true,
    total: 144000, degraded: [], sources: {},
    description: { available: true, total: 100, described: 70, ratio: 0.7 },
    last_error: null,
  }],
  profiles: [{
    code: 'main', label: 'основной', session: 'ok',
    session_checked: '2026-11-29T09:00:00+00:00', applied: 3, today: 1,
    window24: 2, window_cap: 45,
    window_free_at: '2026-11-30T09:00:00+00:00',
    last_applied: '2026-11-29T08:00:00+04:00',
    last_sync: '2026-11-30T05:00:00+00:00',
  }],
  sync: { last_sync: '2026-11-30T05:00:00+00:00', by_account: { main: '2026-11-30T05:00:00+00:00' } },
  profiles_error: null,
};

describe('renderHealth', () => {
  it('renders report, sources, descriptions, history, profiles and one error', async () => {
    const calls = mockFetch(PAYLOAD);
    const container = root();
    const signal = { aborted: false };

    await renderHealth(container, signal);

    const html = container.innerHTML;
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/health/history');
    assert.equal(calls[0].options.signal, signal);
    assert.ok(html.includes('неполный сбор (degraded)'));
    assert.ok(html.includes('последний успешный сбор (ok)'));
    assert.ok(html.includes('последний сохранённый срез'));
    assert.ok(html.includes('144360'));
    assert.ok(html.includes('20976'));
    assert.ok(html.includes('260'));
    assert.ok(html.includes('75%'));
    assert.ok(html.includes('70%'));
    assert.ok(html.includes('основной'));
    assert.ok(html.includes('2026-11-30T05:00:00+00:00') === false);
    assert.equal(html.split('Timeout 30s').length - 1, 1);
    assert.ok(html.includes('insight-scroll'));
    assert.ok(html.includes('insight-stat'));
    assert.ok(!html.includes('insight-body'));
    assert.ok(!html.includes('Обзор поиска'));
    assert.ok(!html.includes('>Обновить<'));
    assert.ok(!html.includes('+00:00'));
    assert.ok(!html.includes('.000'));
    assert.match(html, /\d{2}\.\d{2}\.\d{4}/);
    assert.match(html, /\d{2}:\d{2}/);
  });

  it('does not repeat the saved-snapshot stat when it equals the successful one', async () => {
    mockFetch({ ...PAYLOAD, last_saved: { ...PAYLOAD.last_success } });
    const container = root();

    await renderHealth(container, undefined);

    assert.equal(container.innerHTML.split('последний сохранённый срез').length - 1, 0);
    assert.equal(container.innerHTML.split('последний успешный сбор (ok)').length - 1, 1);
  });

  it('tolerates an empty/old payload without undefined or exceptions', async () => {
    mockFetch({});
    const container = root();

    await renderHealth(container, undefined);

    const html = container.innerHTML;
    assert.ok(html.includes('Источники в отчёте отсутствуют.'));
    assert.ok(html.includes('История прогонов пока пуста.'));
    assert.ok(html.includes('Полнота описаний в старых данных не записана.'));
    assert.ok(html.includes('Профили пока недоступны.'));
    assert.ok(html.includes('Ошибки источников не записаны.'));
    assert.ok(!html.includes('undefined'));
    assert.ok(html.includes('нет данных (unknown)'));
  });

  it('escapes names, errors and labels from files', async () => {
    const payload = {
      ...PAYLOAD,
      current: {
        ...PAYLOAD.current,
        sources: {
          '<img src=x onerror=alert(1)>': {
            ...PAYLOAD.current.sources.hh,
            error: '<script>alert(2)</script>',
          },
        },
      },
      profiles: [{ ...PAYLOAD.profiles[0], label: '<b>bad</b>' }],
      history: [{
        ...PAYLOAD.history[0], degraded: ['<svg onload=alert(3)>'],
      }],
    };
    mockFetch(payload);
    const container = root();

    await renderHealth(container, undefined);

    const html = container.innerHTML;
    assert.ok(!html.includes('<img'));
    assert.ok(!html.includes('<script'));
    assert.ok(!html.includes('<b>'));
    assert.ok(!html.includes('<svg'));
    assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
    assert.ok(html.includes('&lt;script&gt;alert(2)&lt;/script&gt;'));
    assert.ok(html.includes('&lt;b&gt;bad&lt;/b&gt;'));
  });

  it('propagates an HTTP failure before touching the root', async () => {
    mockFetch({}, { ok: false, status: 503 });
    const container = root();

    await assert.rejects(() => renderHealth(container, undefined), /HTTP 503/);
    assert.equal(container.innerHTML, '');
  });

  it('propagates a JSON failure', async () => {
    globalThis.fetch = async () => ({ ok: true, status: 200,
      json: async () => { throw new SyntaxError('bad json'); } });
    const container = root();

    await assert.rejects(() => renderHealth(container, undefined), /bad json/);
    assert.equal(container.innerHTML, '');
  });
});
