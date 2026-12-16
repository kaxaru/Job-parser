"""Смысловые дубли между порталами: разные названия одной вакансии.

Зачем. Точный дедуп (`dedup.py`) склеивает копии по ключу (работодатель, тайтл), и этого
хватает на дословные переопубликации. Но порталы переписывают тайтл: hh отдаёт
«Python-разработчик», hirify — «Разработчик Python», talanto — «Python Backend Engineer».
Ключ у них разный, вакансия — одна. Модуль находит такие пары и отдаёт их ленте как группу:
карточки не удаляются, пользователь видит «возможно, это та же вакансия» и может разъединить.

Что модуль НЕ делает. Не трогает записи, не выбирает победителя и не отправляет отклики.
Точные копии, прошедшие `dedup_cross_source`, вызывающий склеивает сам — сюда подаётся уже
очищенный срез. Результат — `DuplicateGroup` с ID и причинами; решение пользователя живёт
в localStorage ленты, а не здесь.

## Как устроено

1. **Блокировка.** Пары ищутся только внутри (нормированная компания, значимый токен
   названия). Принятая пара обязана иметь Jaccard тайтлов >= `TITLE_WEAK`, то есть хотя бы
   один общий значимый токен, — блокировка ничего не теряет, кроме случаев, отрезанных
   предохранителями ниже. Компания обязательна: анонимные публикации и одноимённые шаблоны
   у разных работодателей не склеиваются.

2. **Попарная проверка** (`_precheck` + `_reasons`), от дешёвого к дорогому:
   - компания: `dedup.norm_employer` (ОПФ, пунктуация, скобки) — равенство. Разные
     написания одной компании («Рога» и «Рога и Копыта») НЕ сливаются: это защита от
     ложной склейки разных работодателей с общим коротким именем;
   - только РАЗНЫЕ порталы (`source`) — история переопубликаций одного портала не наше дело;
   - роль совместима: DEVELOPER — доменный фолбэк, он уступает конкретной роли (Backend,
     Frontend, QA…), две конкретные разные роли — разные специализации;
   - грейд (`Grade.from_title`) не противоречит: junior против senior — разные вакансии;
   - зарплата: разные валюты или середины вилок расходятся больше `SALARY_TOLERANCE` —
     разные вакансии (отсутствие вилки с одной стороны не запрет, но и не доказательство);
   - стек: два непустых набора техов без пересечения — разные вакансии;
   - название: Jaccard значимых токенов после синонимов RU/EN, перестановок, вырезания
     грейда и родовых слов («разработчик», «developer», «инженер»…). Голые родовые тайтлы
     («Разработчик» / «Программист») значимых токенов не дают и не группируются — это
     шаблон, а не признак вакансии;
   - описание: HTML снимается, сравниваются 3-граммы первых `MAX_DESCRIPTION_TOKENS` слов.
     Если ОБА описания содержательны (>= `MIN_DESCRIPTION_CHARS`), их сходство ниже
     `DESC_FLOOR` — это разные вакансии даже при совпавшем названии. Один портал без
     описания (talanto/hirify отдают tldr-заглушки) сравнение не блокирует, но тогда
     название обязано быть сильным (`TITLE_STRONG`).

3. **Без цепочек.** A~B и B~C не означают A~C. Группа растёт от лучшего (по `priority`)
   якоря жадно, и каждый новый участник обязан пройти проверку со ВСЕМИ уже принятыми.
   Поэтому группы всегда клики «каждый с каждым» и не пересекаются, а первый ID —
   предпочтительный: записи обрабатываются в порядке `priority`, затем порядка входа.

## Стоимость и предохранители

Цель — 165k записей. Предобработка линейна (компания, токены тайтла, грейд, роль), описания
читаются ЛЕНИВО и только для пар, прошедших дешёвые проверки, и кэшируются по записи.
Худший случай ограничен явно:

- `MAX_PER_SOURCE` — в бакете (компания, токен) от каждого портала остаются первые записи
  по приоритету. Огромный работодатель с тысячами однотипных вакансий не даёт
  квадратичного взрыва, но кросс-портальные пары не теряются: кэп на источник, а не на
  весь бакет (иначе бакет заполнился бы записями одного hh);
- `MAX_PAIRS` — глобальный потолок проверенных пар; после него новые пары считаются
  несовпавшими (детерминированно, без исключений);
- `MAX_HTML_CHARS`, `MAX_DESCRIPTION_TOKENS` — лишний текст описания не обрабатывается.

Осознанный компромисс: групповая склейка консервативна. Ложная группа стоит дороже
пропущенной (пользователь примет разные вакансии за одну), поэтому при нехватке данных
(нет компании, нет значимого токена, нет описания у обоих) порог выше, а не ниже.
"""
import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

from hrwork.domain.dedup import norm_employer
from hrwork.domain.grade import Grade
from hrwork.domain.models import Vacancy
from hrwork.domain.role import Role
from hrwork.domain.salary import Salary

# ── Пороги ──────────────────────────────────────────────────────────────────────────────
#: Jaccard значимых токенов названия: ниже — пара вообще не рассматривается.
TITLE_WEAK = 0.3
#: Jaccard, при котором название само доказывает тождество (даже без описания).
TITLE_STRONG = 0.75
#: Минимальное сходство 3-грамм описаний, когда оба описания содержательны.
DESC_FLOOR = 0.15
#: Сходство описаний, доказывающее тождество при частично совпавшем названии.
DESC_STRONG = 0.45
#: Короче — не описание, а tldr-заглушка портала (медианы talanto/hirify: 30 и 59 символов).
MIN_DESCRIPTION_CHARS = 200
#: Середины вилок дальше этого — разные вакансии. Вилки нормализованы в net доменом.
SALARY_TOLERANCE = 0.4
#: Предохранители худшего случая, см. шапку модуля. Бакет — (компания, токен); от каждого
#: портала в нём не больше `MAX_PER_SOURCE` записей, поэтому даже у работодателя с тысячами
#: однотипных вакансий пары остаются кросс-портальными.
MAX_PER_SOURCE = 3
MAX_PAIRS = 250_000
MAX_HTML_CHARS = 8_000
MAX_DESCRIPTION_TOKENS = 400


@dataclass(frozen=True)
class DuplicateGroup:
    """Возможная одна вакансия с разных порталов.

    `ids` — ID записей в порядке предпочтения: первый — с портала, который раньше в
    `config.SOURCES` (с него работает автоотклик). `reasons` — почему записи сочтены
    одной вакансией; человекочитаемо, для карточки ленты. Группы не пересекаются:
    ID встречается не больше чем в одной группе.
    """
    ids: tuple[str, ...]
    reasons: tuple[str, ...]


class VacancyRecordLike(Protocol):
    """Носитель записи слоя хранения, без импорта `storage` в домен.

    Совпадает с `repository.VacancyRecord` по полям, которые нужны сравнению: сущность,
    полное HTML-описание и сниппет (фолбэк описания). Домен не знает ни про JSON, ни про
    URL, ни про метаданные enrich.
    """
    vacancy: Vacancy
    description_html: str
    requirement: str


@dataclass(frozen=True)
class _Doc:
    """Предобработанная запись: всё, что нужно дешёвым проверкам, посчитано один раз."""
    vid: str
    source: str
    employer: str
    company: str
    tokens: frozenset[str]
    role: Role
    grade: Grade | None
    salary: Salary | None
    techs: frozenset[str]


# ── Нормализация текста ──────────────────────────────────────────────────────────────────
_SPACE = re.compile(r"\s+")
_PARENS = re.compile(r"\([^)]*\)")
_TITLE_WORD = re.compile(r"[a-zа-я0-9]+")
_DESC_WORD = re.compile(r"[a-zа-я0-9]{3,}")
_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_CYRILLIC = re.compile(r"[а-я]")

#: Слова-синонимы названий и технологий: один канонический токен на смысл.
_SYNONYMS: dict[str, str] = {
    "developer": "разработчик", "developers": "разработчик", "dev": "разработчик",
    "программист": "разработчик", "программистка": "разработчик",
    "разработчица": "разработчик",
    "engineer": "инженер", "engineers": "инженер",
    "manager": "менеджер", "managers": "менеджер",
    "analyst": "аналитик", "analysts": "аналитик",
    "tester": "тестировщик", "testers": "тестировщик", "qa": "тестировщик",
    "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts",
    "питон": "python", "джава": "java",
    "фронтенд": "frontend", "бэкенд": "backend", "фулстек": "fullstack",
    "ml": "ml", "ai": "ai", "ии": "ai",
}

#: Родовые слова роли: не отличают одну вакансию от другой. Убираются ПОСЛЕ синонимов,
#: поэтому «Python Developer» и «Python разработчик» дают одинаковый набор {python}.
_GENERIC: frozenset[str] = frozenset({
    "разработчик", "инженер", "специалист", "менеджер", "аналитик", "тестировщик",
})

#: Токены грейда (те же формы, что ловит `Grade.from_title`). Из набора значимых слов
#: убираются: грейд сравнивается отдельно, и «Senior» с одной стороны против молчания
#: другой не должен понижать сходство названия.
_GRADE_TOKENS: frozenset[str] = frozenset({
    "senior", "сеньор", "синьор", "старший", "старш", "ведущий", "ведущ", "lead",
    "тимлид", "sr", "staff", "principal", "принципал", "архитектор", "architect",
    "middle", "mid", "мидл", "средний", "средн",
    "junior", "джуниор", "младший", "младш", "стажер", "стажёр", "jr", "ученик",
    "интерн", "intern", "trainee",
})

#: Многословные написания -> один токен. Применяются до нарезки на слова.
_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"machine[\s-]+learning"), " ml "),
    (re.compile(r"машинн\w*\s+обучени\w*"), " ml "),
    (re.compile(r"artificial[\s-]+intelligence"), " ai "),
    (re.compile(r"искусственн\w*\s+интеллект\w*"), " ai "),
    (re.compile(r"front[\s-]?end"), " frontend "),
    (re.compile(r"back[\s-]?end"), " backend "),
    (re.compile(r"full[\s-]?stack"), " fullstack "),
    (re.compile(r"data[\s-]+science"), " datasci "),
)

#: Окончания русских слов в названиях: «разработчика» и «разработчик» — одно слово.
#: Английские слова не стеммируются: «devops» -> «devop» было бы хуже, чем ничего.
_RU_ENDINGS: tuple[str, ...] = tuple(sorted((
    "иями", "ями", "ами", "ов", "ев", "ий", "ый", "ых", "ая", "ое", "ые", "ой",
    "ам", "ям", "ах", "ях", "ия", "ии", "а", "я", "ы", "и", "е", "у", "ю", "ь",
), key=len, reverse=True))

#: Стоп-слова описаний: шум, который есть в любом тексте и не говорит о вакансии.
_STOP: frozenset[str] = frozenset({
    "the", "and", "for", "with", "you", "your", "our", "are", "will", "this", "that",
    "from", "have", "has", "not", "all", "can", "they", "their", "its", "was", "were",
    "who", "what", "how", "why", "when", "where", "which", "but", "his", "her", "him",
    "she", "them", "these", "those", "there", "then", "than", "into", "over", "under",
    "more", "most", "some", "any", "out", "off", "per", "via", "also", "just", "very",
    "и", "в", "на", "по", "для", "с", "со", "не", "что", "как", "это", "или", "от",
    "до", "за", "из", "у", "к", "о", "об", "при", "без", "же", "бы", "ли", "то", "так",
    "все", "весь", "мы", "вы", "они", "он", "она", "а", "но", "да", "нет", "если",
    "чтобы", "чем", "уже", "еще", "также", "можно", "нужно", "будет", "есть", "вам",
    "ваш", "ваша", "ваши", "наш", "наша", "наши", "этот", "эта", "эти", "того", "тому",
    "над", "под", "про", "через", "после", "перед", "между", "очень", "более", "менее",
})

#: Валюты, которые порталы пишут по-разному; ключ — каноническая валюта.
_CURRENCY: dict[str, str] = {
    "RUR": "RUB", "RUB": "RUB", "₽": "RUB",
    "USD": "USD", "$": "USD",
    "EUR": "EUR", "€": "EUR",
    "GBP": "GBP", "£": "GBP",
}


def _company_key(employer: str) -> str:
    """Компания для блокировки: без ОПФ, пунктуации и уточнений в скобках."""
    return norm_employer(_PARENS.sub(" ", employer or ""))


def _stem(token: str) -> str:
    """Грубый русский стемминг названий; английское слово возвращается как есть."""
    if not _CYRILLIC.search(token):
        return token
    for ending in _RU_ENDINGS:
        if token.endswith(ending) and len(token) - len(ending) >= 4:
            return token[:-len(ending)]
    return token


def _title_tokens(name: str) -> frozenset[str]:
    """Значимые токены названия: синонимы RU/EN, перестановки, без грейда и родовых слов."""
    text = html.unescape(name or "").lower().replace("ё", "е")
    text = _PARENS.sub(" ", text)
    for rx, repl in _PHRASES:
        text = rx.sub(repl, text)
    text = text.replace("c++", " cpp ").replace("c#", " csharp ").replace("1с", " 1c ")
    tokens: set[str] = set()
    for word in _TITLE_WORD.findall(text):
        if len(word) < 2 or word in _GRADE_TOKENS:
            continue
        token = _SYNONYMS.get(word, word)
        token = _stem(token)
        if token in _GENERIC or token in _GRADE_TOKENS:
            continue
        tokens.add(token)
    return frozenset(tokens)


def _plain_text(raw: str) -> str:
    """HTML -> плоский текст для сравнения. Обрабатывается только начало описания."""
    chunk = raw[:MAX_HTML_CHARS]
    chunk = _SCRIPT.sub(" ", chunk)
    chunk = _TAG.sub(" ", chunk)
    chunk = html.unescape(chunk).lower().replace("ё", "е")
    return _SPACE.sub(" ", chunk).strip()


def _shingles(text: str) -> frozenset[int]:
    """3-граммы значимых слов описания: перестановки предложений не ломают сходство."""
    words = [w for w in _DESC_WORD.findall(text) if w not in _STOP][:MAX_DESCRIPTION_TOKENS]
    if len(words) < 3:
        return frozenset()
    return frozenset(hash((words[i], words[i + 1], words[i + 2]))
                     for i in range(len(words) - 2))


_T = TypeVar("_T")


def _jaccard(left: frozenset[_T], right: frozenset[_T]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _description(record: VacancyRecordLike) -> frozenset[int] | None:
    """Содержательное описание записи (3-граммы) или None, если его нет.

    `description_html` главнее: `requirement` — часто усечённая подпись. Оба источника
    короче `MIN_DESCRIPTION_CHARS` означают «портал описания не дал», а не «описание
    пустое»: именно так выглядят tldr-заглушки talanto/hirify.
    """
    for raw in (record.description_html, record.requirement):
        if not raw:
            continue
        text = _plain_text(raw)
        if len(text) >= MIN_DESCRIPTION_CHARS:
            shingles = _shingles(text)
            if shingles:
                return shingles
    return None


def _doc(record: VacancyRecordLike) -> _Doc | None:
    """Предобработка записи; None — запись в сравнении не участвует (нет опоры)."""
    vacancy = record.vacancy
    company = _company_key(vacancy.employer)
    tokens = _title_tokens(vacancy.name)
    vid = vacancy.id
    if not vid or not company or not tokens:
        return None
    return _Doc(
        vid=vid,
        source=vacancy.source,
        employer=(vacancy.employer or "").strip(),
        company=company,
        tokens=tokens,
        role=vacancy.role,
        grade=Grade.from_title(vacancy.name),
        salary=vacancy.salary,
        techs=frozenset(vacancy.techs),
    )


def _currency(value: str | None) -> str | None:
    if not value:
        return None
    key = value.strip().upper()
    return _CURRENCY.get(key, key)


def _salary_compatible(left: Salary | None, right: Salary | None) -> bool:
    """Вилки не противоречат друг другу. None с одной стороны — не противоречие."""
    if left is None or right is None:
        return True
    left_currency, right_currency = _currency(left.currency), _currency(right.currency)
    if left_currency and right_currency and left_currency != right_currency:
        return False
    left_mid, right_mid = left.mid, right.mid
    if left_mid is None or right_mid is None:
        return True
    high = max(left_mid, right_mid)
    return high <= 0 or abs(left_mid - right_mid) / high <= SALARY_TOLERANCE


#: Роли разработки. DEVELOPER — доменный фолбэк «тайтл роль не назвал, но язык есть»:
#: он не спорит с конкретной ролью разработки (Backend/Frontend/…), но НЕ примиряет
#: разработку с аналитиком, QA или дизайном — это разные специализации.
_DEV_ROLES: frozenset[Role] = frozenset({
    Role.DEVELOPER, Role.BACKEND, Role.FRONTEND, Role.FULLSTACK,
    Role.MOBILE, Role.GAMEDEV, Role.EMBEDDED,
})


def _roles_compatible(left: Role, right: Role) -> bool:
    """Роли совместимы, если равны либо одна из них — DEVELOPER, а другая из разработки."""
    if left is right:
        return True
    return (left in _DEV_ROLES and right in _DEV_ROLES
            and (left is Role.DEVELOPER or right is Role.DEVELOPER))


def _precheck(left: _Doc, right: _Doc) -> float | None:
    """Дешёвые защиты до чтения описаний. None — пара не кандидат; иначе сходство тайтлов."""
    if left.company != right.company or left.source == right.source:
        return None
    if not _roles_compatible(left.role, right.role):
        return None
    if left.grade is not None and right.grade is not None and left.grade is not right.grade:
        return None
    if not _salary_compatible(left.salary, right.salary):
        return None
    if left.techs and right.techs and not left.techs & right.techs:
        return None
    score = _jaccard(left.tokens, right.tokens)
    return score if score >= TITLE_WEAK else None


def _reasons(left: _Doc, right: _Doc, title_score: float,
             left_desc: frozenset[int] | None,
             right_desc: frozenset[int] | None) -> tuple[str, ...] | None:
    """Решение по паре и причины для карточки. None — не одна вакансия."""
    desc_score: float | None = None
    if left_desc is not None and right_desc is not None:
        desc_score = _jaccard(left_desc, right_desc)
        # Оба текста содержательны и почти не пересекаются -> это разные вакансии, даже
        # если название совпало: у одного работодателя бывает несколько одинаковых грейдов.
        if desc_score < DESC_FLOOR:
            return None

    if title_score < TITLE_STRONG and (desc_score is None or desc_score < DESC_STRONG):
        return None

    reasons = [f"совпадает компания: {left.employer}"]
    if title_score >= TITLE_STRONG:
        reasons.append("названия совпадают по смыслу" if title_score >= 0.999
                       else "похожие названия")
    else:
        reasons.append("названия отличаются, но описания почти совпадают")
    common = left.techs & right.techs
    if common:
        reasons.append("общий стек: " + ", ".join(sorted(common)[:3]))
    if left.salary is not None and right.salary is not None:
        reasons.append("сопоставимая зарплата")
    if left_desc is None or right_desc is None:
        reasons.append("описания не хватает для сравнения")
    return tuple(reasons)


def find_groups(records: Sequence[VacancyRecordLike],
                priority: Sequence[str]) -> list[DuplicateGroup]:
    """Сгруппировать смысловые дубли разных порталов, не пересекая группы.

    `records` — срез ПОСЛЕ точного кросс-портального дедупа; точные копии сюда не нужны.
    `priority` — порядок порталов (`config.SOURCES`): первый ID группы берётся с того
    портала, который раньше в списке. Незнакомый источник — в конец.

    Возвращает группы в порядке предпочтения их первых записей. Внутри группы ID идут
    по тому же приоритету. Записи без ID, компании или значимого токена названия в
    группы не попадают: сравнивать нечего, а ложная склейка дороже пропуска.
    """
    rank = {name: i for i, name in enumerate(priority)}
    last = len(rank)
    # Порядок обхода = порядок предпочтения: первый якорь всегда с лучшего портала.
    order = sorted(range(len(records)),
                   key=lambda i: (rank.get(records[i].vacancy.source, last), i))

    docs: list[_Doc] = []
    carriers: list[VacancyRecordLike] = []
    for i in order:
        doc = _doc(records[i])
        if doc is not None:
            docs.append(doc)
            carriers.append(records[i])

    # Блокировка по (компания, значимый токен), не больше MAX_PER_SOURCE записей от
    # портала: у работодателя с тысячами однотипных вакансий сравнение всё равно
    # бессмысленно, но кэп на весь бакет вытеснил бы все порталы, кроме первого.
    buckets: dict[tuple[str, str], list[int]] = {}
    per_source: dict[tuple[str, str, str], int] = {}
    for pos, doc in enumerate(docs):
        for token in doc.tokens:
            source_key = (doc.company, token, doc.source)
            used = per_source.get(source_key, 0)
            if used >= MAX_PER_SOURCE:
                continue
            per_source[source_key] = used + 1
            buckets.setdefault((doc.company, token), []).append(pos)

    neighbors: dict[int, set[int]] = {}
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        for x, i in enumerate(bucket):
            for j in bucket[x + 1:]:
                neighbors.setdefault(i, set()).add(j)
                neighbors.setdefault(j, set()).add(i)

    cache: dict[tuple[int, int], tuple[str, ...] | None] = {}
    desc_cache: dict[int, frozenset[int] | None] = {}

    def description(pos: int) -> frozenset[int] | None:
        if pos not in desc_cache:
            desc_cache[pos] = _description(carriers[pos])
        return desc_cache[pos]

    def match(first: int, second: int) -> tuple[str, ...] | None:
        key = (first, second) if first < second else (second, first)
        if key in cache:
            return cache[key]
        if len(cache) >= MAX_PAIRS:
            return None
        left, right = docs[key[0]], docs[key[1]]
        score = _precheck(left, right)
        result = None if score is None else _reasons(
            left, right, score, description(key[0]), description(key[1]))
        cache[key] = result
        return result

    assigned = [False] * len(docs)
    groups: list[DuplicateGroup] = []
    for anchor in range(len(docs)):
        if assigned[anchor]:
            continue
        members = [anchor]
        # Каждый новый участник проверяется со ВСЕМИ принятыми — так A~B и B~C не дают
        # цепочку A-B-C, если A и C не совпали.
        for candidate in sorted(neighbors.get(anchor, set())):
            if assigned[candidate]:
                continue
            if all(match(candidate, member) is not None for member in members):
                members.append(candidate)
        if len(members) < 2:
            continue
        for member in members:
            assigned[member] = True
        reasons: list[str] = []
        for member in members[1:]:
            for reason in match(member, anchor) or ():
                if reason not in reasons:
                    reasons.append(reason)
        groups.append(DuplicateGroup(
            ids=tuple(docs[member].vid for member in members),
            reasons=tuple(reasons),
        ))
    return groups
