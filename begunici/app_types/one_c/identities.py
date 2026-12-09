from hashlib import sha256

from django.core.exceptions import ValidationError
from django.db.models import Q

from .models import ExportDocument, OperationIdentity


KEY_FIELDS = {
    "supplier": ("org_id", "partner_id", "incoming_date", "incoming_number"),
    "retail-report": ("org_id", "cash_register_id", "date", "shift"),
    "retail-receipt": ("org_id", "cash_register_id", "date", "shift", "receipt_number"),
}
COLLISION = "Эта накладная или кассовая операция уже выгружена. Откройте её карточку либо разберите конфликт истории."
PRICE_DAY_KIND = "price-item-day"


def supplier_key(name):
    name = " ".join(name.casefold().split())
    return f"supplier:{sha256(name.encode()).hexdigest()}" if name else ""


def identity_key(kind, header):
    if kind == "prices":
        if not header.get("price_type_id") or not header.get("date"):
            return ""
        # A separate minute is required; sub-minute splitting is not proven in the receiver.
        minute = str(header.get("time") or "00:00:00")[:5]
        payload = "\x1f".join((str(header["price_type_id"]).lower(), str(header["date"]), minute))
        return sha256(payload.encode()).hexdigest()
    fields = KEY_FIELDS.get(kind, ())
    if not fields or any(not header.get(field) for field in fields):
        return ""
    return sha256("\x1f".join(str(header[field]).strip().casefold() for field in fields).encode()).hexdigest()


def check_identity(document, header, *, reserve=False):
    key = identity_key(document.kind, header)
    if not key:
        return ""
    operation = document.root_id or document.pk
    if document.kind == "retail-report":
        unresolved = ExportDocument.objects.filter(
            kind=document.kind, prepared_at__isnull=False, data__header__org_id=str(header["org_id"]),
            data__header__cash_register_id=str(header["cash_register_id"]), data__header__date=str(header["date"]),
        ).filter(Q(data__header__shift__isnull=True) | Q(data__header__shift="")).exclude(
            Q(pk=operation) | Q(root_id=operation),
        ).exclude(replacement__prepared_at__isnull=False)
        if unresolved.exists():
            raise ValidationError("За эту дату есть старый отчёт без номера смены. Сначала уточните его в новой редакции.")
    records = OperationIdentity.objects.filter(kind=document.kind, key=key)
    if reserve:
        known, _ = OperationIdentity.objects.get_or_create(kind=document.kind, key=key, defaults={"operation_id": operation})
    else:
        known = records.first()
    if known is not None and known.operation_id != operation:
        if document.kind == "prices":
            raise ValidationError("Для этого типа цен и минуты уже есть установка. Дополните её отдельной редакцией или выберите другое время.")
        raise ValidationError(COLLISION)
    return key


def price_identity_current(document):
    if document.kind != "prices":
        return True
    key = identity_key("prices", document.data.get("header", {}))
    return bool(key and OperationIdentity.objects.filter(
        kind="prices", key=key, operation_id=document.root_id or document.pk,
    ).exists())
