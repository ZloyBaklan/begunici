from hashlib import sha256

from django.core.exceptions import ValidationError
from django.db.models import Q

from .enterprise import document_datetime
from .identities import PRICE_DAY_KIND
from .models import ExportDocument, OperationIdentity


class PriceDayCollision(ValidationError):
    def __init__(self, message, document_id=None):
        super().__init__(message)
        self.document_id = document_id


def price_day_keys(header, rows):
    kind, day = header.get("price_type_id"), header.get("date")
    if not kind or not day:
        return {}
    return {
        sha256("\x1f".join((str(kind).lower(), str(day), str(row["item_id"]).lower())).encode()).hexdigest():
        row["item_name"]
        for row in rows if row.get("item_id")
    }


def price_rows_current(document):
    if document.kind != "prices":
        return True
    data = document.data
    keys = price_day_keys(data.get("header", {}), data.get("lines", []))
    return bool(keys) and OperationIdentity.objects.filter(
        kind=PRICE_DAY_KIND, key__in=keys, operation_id=document.root_id or document.pk,
    ).count() == len(keys)


def reserve_price_days(document, header, rows, *, reserve=False):
    if document.kind != "prices":
        return
    owner = document.root_id or document.pk
    keys = price_day_keys(header, rows)
    if reserve:
        # Acquire reservations in the same order for overlapping multi-line documents.
        for key in sorted(keys):
            entry, _ = OperationIdentity.objects.get_or_create(
                kind=PRICE_DAY_KIND, key=key, defaults={"operation_id": owner},
            )
            if entry.operation_id != owner:
                _price_collision(keys[key], entry.operation)
    else:
        entry = OperationIdentity.objects.filter(kind=PRICE_DAY_KIND, key__in=keys).exclude(
            operation_id=owner,
        ).select_related("operation").first()
        if entry:
            _price_collision(keys[entry.key], entry.operation)


def _price_collision(name, original):
    if original is None:
        raise PriceDayCollision(f"«{name}»: по этой дате и типу цены есть конфликт прежних установок. Сначала сверьте их с БСХП.")
    latest = original.corrections.order_by("-pk").defer("xml").first() or original
    number = original.data.get("header", {}).get("number") or original.pk
    raise PriceDayCollision(
        f"«{name}»: цена на этот день и тип уже назначена. Исправьте установку № {number}.",
        latest.pk,
    )


def validate_price_installation(document, header, rows):
    if document.kind != "prices":
        return
    item_ids = [str(row["item_id"]) for row in rows]
    if len(set(item_ids)) != len(item_ids):
        raise ValidationError("В установке цен у одной позиции может быть только одна цена.")
    previous = document if document.prepared_at else None
    if not previous and document.root_id:
        previous = ExportDocument.objects.filter(
            Q(pk=document.root_id) | Q(root_id=document.root_id), prepared_at__isnull=False,
        ).order_by("-pk").first()
    if not previous:
        return
    before = previous.data["header"]
    if not before.get("price_type_id") or not before.get("date"):
        raise ValidationError("В старой установке не сохранён тип цен или момент. Сначала сверьте её с БСХП.")
    if str(header["price_type_id"]) != before["price_type_id"] or document_datetime(header) != document_datetime(before):
        raise ValidationError("При исправлении установки сохраните тип цен и точное время исходной выгрузки.")
    missing = [row["item_name"] for row in previous.data.get("lines", []) if row["item_id"] not in item_ids]
    if missing:
        raise ValidationError(
            "Повторный импорт не удаляет прежние цены: " + ", ".join(missing)
            + ". Верните строки в редакцию. Снятие цены оформляется отдельно на стороне БСХП."
        )
