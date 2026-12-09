from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import Q

from .enterprise import line_amount, vat_amount
from .models import ExportDocument, Reference


SHIFT_FIELDS = ("org_id", "cash_register_id", "date", "shift")
PAYMENT_FIELDS = ("cash_paid", "card_paid")


def shift_query(header):
    return {f"data__header__{key}": str(header[key]).strip() for key in SHIFT_FIELDS}


def same_shift(header, other):
    return all(str(header.get(key)) == str(other.get(key)) for key in SHIFT_FIELDS)


def _lock_register(header):
    # Serialize both receipt and report on the same register, including the first export of a shift.
    Reference.objects.select_for_update().filter(kind="cash_register", uid=header["cash_register_id"]).first()


def totals(header, rows):
    values = defaultdict(Decimal)
    for key in PAYMENT_FIELDS:
        values[("payment", key)] += Decimal(header[key])
    for row in rows:
        position = (str(row["item_id"]), str(row["unit_id"]), row["vat"], Decimal(row["price"]))
        values[position + ("quantity",)] += Decimal(row["quantity"])
        values[position + ("amount",)] += line_amount(row)
        values[position + ("vat",)] += vat_amount(row, header | {"includes_vat": "true"})
    return values


def validate_retail(document, header, rows, *, current_export):
    kind = document.kind
    if kind not in {"retail-receipt", "retail-report"}:
        return None
    if not connection.in_atomic_block:
        raise RuntimeError("Retail validation requires a transaction.")
    _lock_register(header)
    prepared = ExportDocument.objects.filter(prepared_at__isnull=False).defer("xml")
    if kind == "retail-report":
        if prepared.filter(kind="retail-receipt", data__header__in_shift_report="false", **shift_query(header)).exists():
            raise ValidationError("По этой смене уже выгружены самостоятельные чеки. Отчёт может задвоить выручку.")
        return None
    if header["in_shift_report"] != "true":
        if prepared.filter(kind="retail-report", **shift_query(header)).exists():
            raise ValidationError("По этой смене уже выгружен отчёт. Самостоятельный чек может задвоить выручку.")
        return None
    report = prepared.filter(kind="retail-report", pk=header["retail_report"]).first()
    if not report or not same_shift(header, report.data["header"]) or not current_export(report):
        raise ValidationError("Нужен актуальный отчёт по той же организации, ККМ, дате и смене.")
    if not report.posting_confirmed_at or not report.posting_reference:
        raise ValidationError("Сначала укажите в карточке отчёта реквизиты проведённого отчёта 1С.")
    if header["card_paid"] and any(str(header.get(key)) != report.data["header"].get(key) for key in ("acquirer_id", "acquirer_contract_id")):
        raise ValidationError("Эквайер и его договор в чеке должны совпадать с отчётом смены.")
    included = prepared.filter(kind="retail-receipt", data__header__in_shift_report="true").filter(
        Q(retail_report_id=report.pk) | Q(data__header__retail_report=report.pk),
    ).order_by("pk")
    latest = {row.root_id or row.pk: row for row in included}
    latest.pop(document.root_id or document.pk, None)
    available = totals(report.data["header"], report.data["lines"])
    used = totals(header, rows)
    for receipt in latest.values():
        for key, value in totals(receipt.data["header"], receipt.data["lines"]).items():
            used[key] += value
    if any(used.get(("payment", key), 0) > available.get(("payment", key), 0) for key in PAYMENT_FIELDS):
        raise ValidationError("Оплаты включённых чеков превышают наличные или безналичные оплаты отчёта смены.")
    if any(value > available.get(key, 0) for key, value in used.items()):
        raise ValidationError("Позиции, суммы или НДС включённых чеков превышают состав отчёта смены.")
    return report
