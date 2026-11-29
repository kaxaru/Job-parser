"""Общий разбор RSS-лент источников (weworkremotely, djinni).

RSS — не JSON: у WWR и Djinni совпадает только конверт (`<rss><channel><item>`), а поля
разные, поэтому общим остаётся разбор конверта, а маппинг живёт в ACL конкретного адаптера.
Своя копия `ET.fromstring(...).findall('.//item')` в двух источниках — тот же класс дефекта,
что дублированные словари грейдов: правка (namespace, проверка корня) разъехалась бы молча.
"""
import xml.etree.ElementTree as ET


def item_slug(it: dict[str, str]) -> str:
    """Стабильный slug карточки: последний сегмент `guid`/`link` без хвостового слэша.

    У WWR и Djinni id вакансии живёт в URL, а не отдельным полем; одна реализация на два
    адаптера — чтобы `djinni_860283-...` и `weworkremotely_...` не разъехались в способе
    вырезания (например, при появлении query-строки).
    """
    key = (it.get("guid") or it.get("link") or "").strip()
    key = key.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return key.rsplit("/", 1)[-1]


def item_sig(it: dict[str, str]) -> str:
    """Маркер изменения RSS-карточки: дата публикации, иначе `guid`."""
    return str(it.get("pubDate") or it.get("guid") or "")


def item_url(it: dict[str, str]) -> str:
    """Ссылка на карточку: `link`, иначе `guid` (у обоих порталов это URL)."""
    return str(it.get("link") or it.get("guid") or "")


def parse_items(raw: bytes) -> list[dict[str, str]] | None:
    """RSS -> список полей `<item>`; `None` — тело не RSS (HTML/редирект/битый XML).

    `None` — это сбой доставки, а не пустая выдача: вызывающий обязан залогировать его и
    не считать «вакансий ноль» здоровым ответом. Поля с namespace (`media:content`)
    отдаются по локальному имени; первое значение тега побеждает.
    """
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError, LookupError):
        return None
    if root.tag.rsplit("}", 1)[-1] != "rss":
        return None
    out: list[dict[str, str]] = []
    for item in root.findall(".//{*}item"):
        fields: dict[str, str] = {}
        for child in item:
            fields.setdefault(child.tag.rsplit("}", 1)[-1], child.text or "")
        out.append(fields)
    return out
