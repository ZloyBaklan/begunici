"""Streaming EnterpriseData 1.20 reader. Only materialize one requested object at a time."""
from collections import Counter
from datetime import datetime
from uuid import UUID
from xml.etree import ElementTree as ET
from xml.parsers import expat

from django.core.exceptions import ValidationError

from .models import FAMILIES

ED = "http://v8.1c.ru/edi/edi_stnd/EnterpriseData/1.20"
MSG = "http://www.1c.ru/SSL/Exchange/Message"
TAGS = {"catalog": "Справочник.Номенклатура", "receipts": "Документ.ПоступлениеТоваровУслуг"}
KEY = "КлючевыеСвойства/"
INCOMING = KEY + "ДанныеВходящегоДокумента/"
MAX_SIZE = 200 * 1024 * 1024


def _text(root, path, limit=350):
    values = root.findall(path)
    if len(values) > 1:
        raise ValidationError(f"В объекте повторяется поле «{path.split('/')[-1]}».")
    value = (values[0].text or "").strip() if values else ""
    if len(value) > limit or any(ord(c) < 32 and not c.isspace() for c in value):
        raise ValidationError(f"Проверьте значение «{path.split('/')[-1]}».")
    return " ".join(value.split())


def _id(root, path, optional=False):
    value = _text(root, path, 40)
    if not value and optional:
        return None
    try:
        uid = UUID(value)
        if uid.int:
            return str(uid)
    except ValueError:
        pass
    raise ValidationError(f"Нет корректного идентификатора 1С в поле «{path}».")


def _date(value):
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        raise ValidationError("Проверьте дату документа в XML.")


def _deleted(node):
    for path in ("ПометкаУдаления", "ПометкаНаУдаление", KEY + "ПометкаУдаления",
                 "ОбщиеСвойстваОбъектовФормата/ПометкаУдаления"):
        flag = _text(node, path).lower()
        if flag in ("true", "1"):
            return True
        if flag not in ("false", "0", ""):
            raise ValidationError("Не удалось прочитать пометку удаления.")
    return False


def _unit(row):
    field = "ЕдиницаИзмерения/"
    classifier = field + "ДанныеКлассификатора/"
    return dict(unit_uid=_id(row, field+"Ссылка", optional=True),
                unit=_text(row, classifier+"Наименование", 60), unit_code=_text(row, classifier+"Код", 32))


def _group(node, path):
    """Include subgroups only when a parent is explicitly in scope in 1C."""
    group = node.find(path + "Группа")
    other = ""
    while group is not None:
        name = _text(group, "Наименование", 250)
        for label in FAMILIES.values():
            if name.casefold() == label.casefold():
                return label
        other = other or name
        group = group.find("Группа")
    return other


def _known(node, path, ids):
    if not ids:
        return None
    try:
        uid = str(UUID((node.findtext(path, "") or "").strip()))
    except ValueError:
        return None
    return uid if uid in ids else None


def _catalog(node, cards):
    group = _group(node, KEY)
    if group not in FAMILIES.values():
        # A known card moved out of scope or was explicitly deleted. Never
        # materialize the details of unrelated catalogue entries.
        uid = _known(node, KEY+"Ссылка", cards)
        if uid:
            return dict(uid=uid, active=False)
        return None
    uid = _id(node, KEY+"Ссылка")
    if _deleted(node):
        return dict(uid=uid, active=False)
    name = _text(node, KEY+"Наименование")
    if not name:
        raise ValidationError("Карточка номенклатуры без названия.")
    return dict(uid=uid, name=name, code=_text(node, KEY+"КодВПрограмме", 64),
                group=group, active=True, **_unit(node))


def _receipt(node, since, stats, cards, previous):
    day = _date(_text(node, KEY+"Дата"))
    if day < since.isoformat():
        stats["early"] += 1
        return
    if _deleted(node) or any(_text(node, path).lower() not in ("", "true", "1")
                            for path in ("Проведен", "Проведён", KEY+"Проведен", "ОбщиеСвойстваОбъектовФормата/Проведен")):
        stats["inactive"] += 1
        uid = _known(node, KEY+"Ссылка", previous)
        if not uid:
            return
        organization = _id(node, KEY+"Организация/Ссылка", optional=True)
        if organization:
            return dict(uid=uid, organization=organization, day=day, number=_text(node, KEY+"Номер", 100), inactive=True)
        return
    number = _text(node, KEY+"Номер", 100)
    incoming = _text(node, INCOMING+"НомерВходящегоДокумента", 100)
    if number.upper().startswith("EDPU-") or incoming.upper().startswith(("ТЕСТ-", "TEST-")):
        stats["test"] += 1
        return
    if _text(node, "ВидОперации") != "ПокупкаУПоставщика":
        stats["other"] += 1
        return
    prefix = "ДанныеНоменклатуры/Номенклатура/"
    lines, ids = [], set()
    for line in node.findall("Товары/Строка"):
        group = _group(line, prefix)
        if not group:
            # Some exports carry a reference only. Resolve it by UUID, never by name.
            group = cards.get(_known(line, prefix+"Ссылка", cards))
        if group not in FAMILIES.values():
            continue
        key = _id(line, "ИдентификаторСтроки")
        if key in ids:
            raise ValidationError(f"В документе {number} повторился идентификатор строки.")
        ids.add(key)
        lines.append(dict(
            key=key, uid=_id(line, prefix+"Ссылка"), name=_text(line, prefix+"Наименование"),
            group=group, amount=_text(line, "Количество", 50),
            price=_text(line, "Цена"), total=_text(line, "Сумма"), vat=_text(line, "СуммаНДС"), **_unit(line),
        ))
    if not lines and not _known(node, KEY+"Ссылка", previous):
        stats["irrelevant"] += 1
        return
    incoming_day = _text(node, INCOMING+"ДатаВходящегоДокумента")
    doc = dict(uid=_id(node, KEY+"Ссылка"), organization=_id(node, KEY+"Организация/Ссылка"),
               org_name=_text(node, KEY+"Организация/Наименование"), day=day, number=number, incoming=incoming,
               incoming_day=_date(incoming_day) if incoming_day else None,
               supplier=_text(node, KEY+"Контрагент/Наименование", 250),
               supplier_uid=_id(node, KEY+"Контрагент/Ссылка", optional=True),
               warehouse=_text(node, "Склад/Наименование"), warehouse_uid=_id(node, "Склад/Ссылка", optional=True),
               vat_included=_text(node, "СуммаВключаетНДС"), lines=sorted(lines, key=lambda line: line["key"]))
    return doc


def read_xml(upload, kind, since=None, *, cards=None, previous=()):
    cards = cards or {}
    if not upload or not upload.name.lower().endswith(".xml"):
        raise ValidationError("Выберите выгрузку XML из 1С.")
    if upload.size > MAX_SIZE:
        raise ValidationError("Размер XML превышает 200 МБ.")
    parser = expat.ParserCreate(namespace_separator="|")
    parser.buffer_text = True
    stats, records, stack, header = Counter(), {}, [], {}
    obj = None
    nodes = size = chars = 0

    def reject(*_):
        raise ValidationError("DTD и внешние сущности не поддерживаются.")

    def start(tag, attrs):
        nonlocal obj, nodes, chars
        stack.append(tag)
        nodes += 1
        depth = len(stack)
        if depth > 64 or nodes > 8_000_000 or len(tag) > 512 or len(attrs) > 100:
            raise ValidationError("Слишком сложная структура XML.")
        if depth == 1 and tag not in ("Message", MSG+"|Message"):
            raise ValidationError("Ожидается выгрузка 1С EnterpriseData 1.20.")
        if depth == 2 and tag.rpartition("|")[2] == "Body":
            if tag != ED+"|Body" or stats["body"]:
                raise ValidationError("Проверьте формат Body. Нужен EnterpriseData 1.20.")
            stats["body"] = 1
        if depth == 3 and stack[1] == ED+"|Body" and tag == ED+"|"+TAGS[kind]:
            obj, chars = ET.TreeBuilder(), 0
        if obj is not None:
            obj.start(tag.removeprefix(ED+"|"), {})

    def data(text):
        nonlocal chars
        if obj is not None:
            chars += len(text)
            if chars > 3_000_000:
                raise ValidationError("Слишком большой объект в XML.")
            obj.data(text)
        elif len(stack) == 3 and stack[1] == MSG+"|Header" and stack[2] in (MSG+"|CreationDate", MSG+"|Format"):
            key = stack[2].split("|")[-1]
            header[key] = header.get(key, "") + text
            if len(header[key]) > 200:
                raise ValidationError("Проверьте заголовок XML.")

    def end(tag):
        nonlocal obj
        if obj is not None:
            obj.end(tag.removeprefix(ED+"|"))
            if len(stack) == 3:
                node, obj = obj.close(), None
                stats["total"] += 1
                if stats["total"] > 50000:
                    raise ValidationError("Больше 50 000 объектов. Разделите выгрузку.")
                row = _catalog(node, cards) if kind == "catalog" else _receipt(node, since, stats, cards, previous)
                if row:
                    uid = row["uid"]
                    if uid in records:
                        if records[uid] != row:
                            raise ValidationError("В одном файле две разные версии одного объекта 1С.")
                        stats["repeated"] += 1
                    records[uid] = row
        stack.pop()

    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, data
    try:
        for chunk in upload.chunks(chunk_size=131072):
            size += len(chunk)
            if size > MAX_SIZE:
                raise ValidationError("Размер XML превышает 200 МБ.")
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except expat.ExpatError:
        raise ValidationError(f"Некорректный XML, строка {parser.CurrentLineNumber}.")
    if header.get("Format", ED).strip() != ED or not stats["body"]:
        raise ValidationError("Нужен формат EnterpriseData 1.20.")
    if not stats["total"]:
        raise ValidationError("В выгрузке нет объектов «" + TAGS[kind] + "». Проверьте выбранный файл.")
    return list(records.values()), dict(stats, exported=header.get("CreationDate", "").strip())
