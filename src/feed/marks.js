/* Marks-сервис — граница сайд-эффектов: localStorage + REST /api/marks +
   экспорт/импорт + ленивая загрузка описаний. Состоянием не владеет (оно в Store),
   только выполняет IO и возвращает данные/промисы.

   Источник правды на диске — data/marks.json. serve-режим автосейвит туда (POST патчем:
   только изменённые метки + явные снятия), file:// — localStorage + вшитые SAVED_MARKS. */

const STATUS_KEY = 'hh_feed_status_v1';
const OUTBOX_KEY = 'hh_feed_pending_marks_v1';

/* Только недоставленные изменения ЭТОЙ вкладки. Вшитый снимок и localStorage
   могут содержать отметки, которые уже сняли с другого устройства. */
export function rememberPendingMarks(patch) {
  try {
    if (isEmptyMarksPatch(patch)) sessionStorage.removeItem(OUTBOX_KEY);
    else sessionStorage.setItem(OUTBOX_KEY, JSON.stringify(patch));
  } catch { /* хранилище отключено: отправка из памяти по-прежнему возможна */ }
}

export function restorePendingMarks(base) {
  try {
    const pending = JSON.parse(sessionStorage.getItem(OUTBOX_KEY));
    if (pending) return applyMarksPatch(base, pending);
  } catch { /* нет sessionStorage либо запись повреждена */ }
  return base;
}

/** Стартовые отметки: диск (вшитый SAVED_MARKS) под локальными правками localStorage. */
export function loadInitialMarks() {
  const disk = (typeof SAVED_MARKS !== 'undefined' && SAVED_MARKS) ? SAVED_MARKS : {};
  let local = {};
  try { local = JSON.parse(localStorage.getItem(STATUS_KEY)) || {}; } catch { local = {}; }
  return { ...disk, ...local };
}

export function saveLocal(marks) {
  try { localStorage.setItem(STATUS_KEY, JSON.stringify(marks)); } catch { /* нет localStorage */ }
}

/** Патч отметок: только изменённые пары `set` и явные снятия `remove`.
    Полная карта здесь не годится: соседняя вкладка отклонила другую вакансию, и её
    правка, которой нет в нашей старой копии, была бы затёрта (R2-P1.7). */
export function marksDiff(next, base) {
  const set = {};
  for (const [id, mark] of Object.entries(next)) {
    if (base[id] !== mark) set[id] = mark;
  }
  const remove = Object.keys(base).filter(id => !(id in next));
  return { set, remove };
}

export function isEmptyMarksPatch(patch) {
  return Object.keys(patch.set).length === 0 && patch.remove.length === 0;
}

/** Наложить УЖЕ ОТПРАВЛЕННЫЙ патч на известное серверное состояние.
    Клиент обновляет базу оптимистично: сервер мог отбросить снятие `applied`
    (отклик необратим), но повторять его на каждой правке незачем. */
export function applyMarksPatch(base, patch) {
  const next = { ...base, ...patch.set };
  for (const id of patch.remove) delete next[id];
  return next;
}

/** POST изменений отметок на сервер (serve-режим). Бросает при ошибке — в т.ч. на HTTP-статус:
    fetch реджектится только на сетевом сбое, 500 без проверки дал бы ложное «✓». */
export async function pushServer(patch) {
  const r = await fetch('api/marks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ set: patch.set, remove: patch.remove }),
  });
  if (!r.ok) throw new Error(`marks save: HTTP ${r.status}`);
}

/** Отклик в фоне через локальный сервер (serve-режим): сервер сам жмёт «Откликнуться»
    в Playwright и шлёт письмо в чат. Возвращает {status, letter, operation_id}. Бросает
    на HTTP-ошибке. Медленно (браузер + DDoS-Guard) — вызывающий показывает индикатор.

    `employer` уезжает в журнал откликов вместе с названием и фиксируется В МОМЕНТ КЛИКА:
    к моменту дренажа очереди вакансия уходит из выдачи, и карточка-призрак (syntheticCard)
    не находится поиском по компании (инцидент 01.08.2026). Значение — как в кеше, БЕЗ
    префикса «ИП»: его дорисовывает интерфейс HH. Необязателен — сервер терпит его отсутствие.

    `operationId` — стабильный ключ попытки (P1.8). По нему сервер различает повтор после
    таймаута и второй отклик: повтор с тем же id вернёт состояние уже начатой операции.
    Пустой id не шлём — старый сервер/клиент работают как раньше (ключом станет id вакансии). */
export async function applyVacancy(id, url, cover, name, employer = '', operationId = '') {
  const body = { id, url, cover, name, employer };
  if (operationId) body.operation_id = operationId;
  const r = await fetch('api/apply', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`apply: HTTP ${r.status}`);
  return r.json();
}

/** GET произвольного JSON-эндпоинта сервера -> объект или null (file:// / нет сервера).
    Для живого оверлея форм/статусов поверх статики (без пересборки ленты). */
export async function pullJson(path) {
  try {
    const r = await fetch(path, { cache: 'no-store' });
    if (!r.ok) return null;
    const obj = await r.json();
    return (obj && typeof obj === 'object') ? obj : {};
  } catch {
    return null;   /* file:// — сервера нет */
  }
}

/* Скачивание marks.json: ссылка живёт до клика браузера, после — освобождаем URL. */
const DOWNLOAD_URL_REVOKE_MS = 1000;

export function exportMarks(marks) {
  const blob = new Blob([JSON.stringify(marks, null, 0)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'marks.json';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), DOWNLOAD_URL_REVOKE_MS);
}

/** Прочитать marks.json из файла -> объект отметок (или null при ошибке). */
export function importMarks(file) {
  return new Promise(resolve => {
    const rd = new FileReader();
    rd.onload = () => {
      let obj;
      try { obj = JSON.parse(rd.result); } catch { obj = null; }
      resolve(obj && typeof obj === 'object' ? obj : null);
    };
    rd.readAsText(file);
  });
}

/* Описания вынесены в feed-desc.js (грузятся ЛЕНИВО при первом открытии модалки).
   Через <script> (не fetch) — чтобы работало из file:// (там fetch блокируется CORS). */
let _descPromise = null;
export function loadDescriptions() {
  if (window.__DESC) return Promise.resolve(window.__DESC);
  if (_descPromise) return _descPromise;
  const p = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    /* ?v= — та же версия сборки, что у feed.css/feed-data.js/feed.js (window.FEED_VERSION
       из шаблона): после пересборки браузер иначе отдаёт старый lazy-файл, и модалка
       показывает «Описание не собрано». Версия есть только в собранной ленте; офлайн-тесты
       без неё грузят файл как есть. */
    s.src = (typeof window !== 'undefined' && window.FEED_VERSION)
      ? `feed-desc.js?v=${window.FEED_VERSION}` : 'feed-desc.js';
    s.onload = () => resolve(window.__DESC || {});
    s.onerror = () => reject(new Error('feed-desc.js не загружен'));
    document.head.appendChild(s);
  });
  /* Кешируем ТОЛЬКО успех: отвергнутый промис, оставленный в _descPromise, блокировал
     описания до перезагрузки страницы — один обрыв сети при первом открытии модалки, и
     дальше каждая карточка показывала «Не удалось загрузить описание» (08.08.2026).
     Сбрасываем ссылку, если она всё ещё указывает на этот промис: параллельная попытка,
     успевшая записать свой, не должна быть затёрта. */
  p.catch(() => { if (_descPromise === p) _descPromise = null; });
  _descPromise = p;
  return p;
}
