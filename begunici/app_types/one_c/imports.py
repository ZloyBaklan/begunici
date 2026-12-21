"""Plan first, then revalidate the same document versions inside a single stock transaction."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
import re
from uuid import NAMESPACE_URL, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .catalog import active_items, catalog_date, catalog_plan, lock_state, lookup, products, save_catalog
from .models import FAMILIES, ImportBatch, Receipt, SyncState
from .permissions import require_one_c
from .receiving import invoice_number, manual_risk, prepare_lines, receive
from .xml_reader import read_xml


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _converted(line, card):
    if (not line["unit"] or not card.unit or
        (line["unit_uid"] and card.unit_uid and line["unit_uid"] != str(card.unit_uid)) or
        (line["unit_code"] and card.unit_code and line["unit_code"] != card.unit_code) or
        line["unit"].casefold() != card.unit.casefold()):
        raise ValidationError(f'{card.name} — в накладной «{line["unit"]}», в карточке «{card.unit}». Проверьте единицы.')
    if not re.fullmatch(r"[0-9]{1,14}([.][0-9]{1,12})?", line["amount"]) or Decimal(line["amount"]) <= 0:
        raise ValidationError(f"{card.name} — проверьте количество в накладной.")
    return Fraction(line["amount"]) * Fraction(card.local_quantity) / Fraction(card.xml_quantity)


def _amount(value):
    if (value * 1000).denominator != 1 or value > 999999999:
        raise ValidationError("После пересчёта количество не помещается в складскую точность 0,001.")
    return format(Decimal(int(value * 1000)) / 1000, "f")


def _invoice_keys(supplier, supplier_uid, incoming, incoming_day, day):
    number = invoice_number(incoming)
    if not number:
        return set()
    return {(key, number, str(incoming_day or day)) for key in (supplier.casefold().strip(), supplier_uid) if key}


def _prepare(doc, cards, available, past, invoices):
    prev = past.get((doc["organization"], doc["uid"]))
    if doc.get("inactive"):
        if not prev:
            return None
        return dict(uid=doc["uid"], number=prev.number, day=doc["day"], supplier=prev.supplier,
                    inputs=prev.lines["source"], parts=prev.lines["stock"], status="changed",
                    problems=["В 1С документ снят с проведения или удалён. Проверьте прежний приход в сервисе."])
    day = date.fromisoformat(doc["day"])
    number = doc["incoming"] or doc["number"]
    supplier = doc["supplier"]
    fingerprint = digest(doc)
    errors, warnings, parts, inputs = [], [], {}, []
    totals = defaultdict(lambda: defaultdict(Fraction))
    for line in doc["lines"]:
        card = cards.get(line["uid"])
        if line["group"] not in FAMILIES.values():
            continue
        if card and card.group == line["group"] and card.family == "skip":
            continue
        inputs.append(line)
        title = line["name"] or line["uid"]
        if not card or card.group != line["group"]:
            errors.append(f"{title} — обновите номенклатуру.")
        elif not lookup(card, available):
            errors.append(f"{title} — выберите соответствие и единицу.")
        else:
            try:
                totals[card.family][card.local_id] += _converted(line, card)
            except ValidationError as exc:
                errors.extend(exc.messages)
    if not inputs and not prev:
        return None
    mappings = {line["uid"]: [c.family, c.local_id, c.local_unit, str(c.xml_quantity), str(c.local_quantity)]
                for line in inputs if (c := cards.get(line["uid"]))}
    info = dict(uid=doc["uid"], fingerprint=fingerprint, number=doc["number"], day=doc["day"], mappings=mappings,
                incoming=doc["incoming"], incoming_day=doc["incoming_day"], supplier=supplier,
                warehouse=doc["warehouse"], organization=doc["org_name"], inputs=inputs, parts=parts)
    if prev:
        if prev.fingerprint != fingerprint:
            return dict(info, status="changed", problems=["Состав или реквизиты ранее принятой накладной изменились. Сверьте вручную."])
        if any(d and d.state != "posted" for d in (prev.feed, prev.vet)):
            return dict(info, status="changed", problems=["Приход отменён в сервисе. Автоматически повторять его нельзя."])
        if errors or prev.lines.get("mappings") != mappings:
            return dict(info, status="changed", problems=["Сопоставления изменились после приёма. Проверьте прежнюю накладную."])
        return dict(info, status="known", problems=["Документ уже учтён."])
    if day > timezone.localdate():
        errors.append("Дата документа ещё не наступила.")
    if not supplier or not number or len(supplier) > 200:
        errors.append("Проверьте поставщика и номер накладной.")
    if not errors:
        for family, quantities in sorted(totals.items()):
            try:
                lines = prepare_lines(family, [
                    {"product": pk, "amount": _amount(quantity)} for pk, quantity in sorted(quantities.items())
                ])
                parts[family] = lines
                risk = manual_risk(family, day, number, supplier, lines)
                if risk:
                    warnings.append(risk)
            except ValidationError as exc:
                errors.extend(exc.messages)
    keys = _invoice_keys(supplier, doc["supplier_uid"], doc["incoming"], doc["incoming_day"], day)
    if keys & invoices:
        warnings.append("Совпадают поставщик, дата и входящий номер с другой накладной.")
    invoices.update(keys)
    status = "blocked" if errors else "risk" if warnings else "ready"
    return dict(info, status=status, problems=list(dict.fromkeys(errors + warnings)))


def receipts_plan(docs):
    cards = {str(c.uid): c for c in active_items()}
    available = products()
    past = {}
    invoices = set()
    for prev in Receipt.objects.select_related("feed", "vet"):
        past[str(prev.organization), str(prev.uid)] = prev
        invoices.update(_invoice_keys(prev.supplier, prev.lines.get("supplier_uid"), prev.incoming, prev.incoming_day, prev.day))
    counts, results = Counter(), []
    organizations = set()
    for doc in sorted(docs, key=lambda x: (x["day"], x["number"], x["uid"])):
        entry = _prepare(doc, cards, available, past, invoices)
        if entry:
            organizations.add(doc["organization"])
            results.append(entry)
            counts[entry["status"]] += 1
        elif not doc.get("inactive"):
            counts["irrelevant"] += 1
    if len(organizations) > 1:
        raise ValidationError("Выгрузите поступления одной организации.")
    if past and organizations and not organizations.issubset({org for org, _ in past}):
        raise ValidationError("Организация не совпадает с предыдущими поступлениями. Проверьте базу 1С.")
    return dict(counts), results


def _plan(kind, rows):
    if kind == "catalog":
        counts, results, *_ = catalog_plan(rows)
    else:
        counts, results = receipts_plan(rows)
    return counts, results


def preview(user, upload, kind, since=None):
    require_one_c(user)
    cards = {str(pk): group for pk, group in active_items().values_list("uid", "group")}
    previous = set()
    if kind == "receipts":
        if not isinstance(since, date) or since > timezone.localdate():
            raise ValidationError("Укажите дату начала не позднее сегодняшней.")
        if not cards:
            raise ValidationError("Сначала загрузите номенклатуру из 1С.")
        previous = {str(pk) for pk in Receipt.objects.values_list("uid", flat=True)}
    rows, stats = read_xml(upload, kind, since, cards=cards, previous=previous)
    if kind == "catalog":
        dt = catalog_date(stats["exported"])
        if dt and SyncState.objects.filter(pk=1, catalog_date__gt=dt).exists():
            raise ValidationError("Эта выгрузка старше уже загруженной номенклатуры.")
    counts, results = _plan(kind, rows)
    summary = {**stats, **counts}
    if kind == "receipts":
        summary["irrelevant"] = counts.get("irrelevant", 0) + stats.get("irrelevant", 0)
    ImportBatch.objects.filter(applied__isnull=True, expires__lte=timezone.now()).delete()
    batch = ImportBatch.objects.create(
        user=user, kind=kind, filename=upload.name[:240], since=since, summary=summary,
        payload=rows, digest=digest((counts, results)),
    )
    return batch, results


def _record(user, batch, doc, row):
    day = date.fromisoformat(doc["day"])
    saved = {}
    for family, lines in row["parts"].items():
        token = uuid5(NAMESPACE_URL, f'begunici/receipts/{doc["organization"]}/{doc["uid"]}/{family}')
        saved[family] = receive(user, family, day, doc["incoming"] or doc["number"], doc["supplier"], lines, token)
    Receipt.objects.create(
        batch=batch, organization=doc["organization"], uid=doc["uid"], fingerprint=row["fingerprint"],
        day=day, incoming_day=doc["incoming_day"], incoming=doc["incoming"], supplier=doc["supplier"],
        number=doc["number"], lines={"source": row["inputs"], "stock": row["parts"], "mappings": row["mappings"],
                                     "supplier_uid": doc["supplier_uid"], "warehouse": doc["warehouse"],
                                     "warehouse_uid": doc["warehouse_uid"], "org_name": doc["org_name"],
                                     "reviewed_risk": row["status"] == "risk"}, **saved,
    )


@transaction.atomic
def confirm(user, pk, approved=()):
    require_one_c(user)
    state = lock_state()
    batch = ImportBatch.objects.select_for_update().filter(pk=pk, user=user).first()
    if not batch or batch.expires <= timezone.now():
        raise ValidationError("Время проверки истекло. Выберите файл заново.")
    if batch.applied:
        raise ValidationError("Эта загрузка уже подтверждена.")
    if batch.kind == "catalog":
        counts, results, creates, updates = catalog_plan(batch.payload)
    else:
        from begunici.app_types.feed_inventory import services as feed
        from begunici.app_types.vet_inventory import services as vet
        # The same locks as manual receipts, always in the same order.
        feed.lock(user)
        vet.lock(user, allow_receiving=True)
        counts, results = receipts_plan(batch.payload)
    if digest((counts, results)) != batch.digest:
        raise ValidationError("После проверки изменились данные. Заново проверьте файл перед подтверждением.")
    if batch.kind == "catalog":
        save_catalog(creates, updates, batch.summary["exported"], state)
    else:
        approved = set(approved)
        if approved.difference(r["uid"] for r in results if r["status"] == "risk"):
            raise ValidationError("Неизвестная накладная в подтверждении.")
        docs = {d["uid"]: d for d in batch.payload}
        imported = 0
        for row in results:
            if row["status"] == "ready" or row["uid"] in approved:
                _record(user, batch, docs[row["uid"]], row)
                imported += 1
        batch.summary["imported"] = imported
        state.since = batch.since
        state.save(update_fields=["since"])
    batch.payload = []
    batch.applied = timezone.now()
    batch.save(update_fields=["payload", "summary", "applied"])
    return batch
