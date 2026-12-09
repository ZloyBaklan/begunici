import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from begunici.app_types.inventory.models import Document, StockMovement
from begunici.app_types.one_c.models import ExportDocument
from begunici.app_types.one_c.permissions import can_access_one_c
from begunici.app_types.one_c.sources import source_key, take_snapshot


class Command(BaseCommand):
    help = "Link checked Begunici invoices to existing BSHP sales without generating XML."

    def add_arguments(self, parser):
        parser.add_argument("manifest", type=Path)
        parser.add_argument("--user", required=True, help="Record the match under this Admin or Finance user.")
        parser.add_argument("--apply", action="store_true", help="Save the links locally.")

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(username=options["user"]).first()
        if not can_access_one_c(user):
            raise CommandError("Укажите пользователя с доступом к разделу 1С.")
        try:
            manifest = json.loads(options["manifest"].read_text(encoding="utf-8-sig"))
            if manifest["version"] != 1 or not manifest["sales"] or not manifest["evidence"].strip():
                raise ValueError("Invalid sale matching manifest.")
            if len({row["invoice"] for row in manifest["sales"]}) != len(manifest["sales"]):
                raise ValueError("Duplicate invoice in manifest.")
            if len({UUID(row["document_id"]) for row in manifest["sales"]}) != len(manifest["sales"]):
                raise ValueError("Duplicate BSHP sale in manifest.")
            with transaction.atomic():
                results = [link_sale(row, manifest["evidence"], user, apply=options["apply"])
                           for row in sorted(manifest["sales"], key=lambda row: row["invoice"])]
        except (IntegrityError, InvalidOperation, KeyError, OSError, TypeError, ValidationError, ValueError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write("\n".join(results))


def link_sale(entry, evidence, user, *, apply):
    pk = entry["invoice"]
    number = entry["number"]
    uid = UUID(entry["document_id"])
    obj = Document.objects.select_for_update().filter(pk=pk, kind="invoice", state="confirmed").first()
    if obj is None or obj.date.isoformat() != entry["date"] or obj.payload.get("customer", "") != entry["customer"]:
        raise CommandError(f"Накладная № {pk}: не совпали статус, дата или покупатель.")
    rows = match_lines(obj, entry)
    key = source_key("sale", obj)
    source = take_snapshot("sale", obj)
    data = {
        "header": {"number": number, "date": entry["date"]},
        "matched_sale": {
            "partner_name": entry["partner_name"], "partner_code": entry["partner_code"],
            "partner_id": str(UUID(entry["partner_id"])), "contract_name": entry["contract_name"],
            "contract_id": str(UUID(entry["contract_id"])), "lines": rows, "evidence": evidence,
        },
    }
    doc = ExportDocument.objects.select_for_update().filter(kind="sale", source_key=key).first()
    if doc is not None:
        if (doc.uid == uid and doc.source == source and doc.data == data and not doc.prepared_at
                and not doc.xml and not doc.bshp_xml and not hasattr(doc, "replacement")):
            return f"Накладная № {pk} → {number}: уже связана."
        raise CommandError(f"Накладная № {pk}: уже есть другое сопоставление или выгрузка. Ничего не перезаписано.")
    if ExportDocument.objects.filter(uid=uid).exists():
        raise CommandError(f"{number}: UUID уже используется в другом документе Begunici.")
    if apply:
        ExportDocument.objects.create(kind="sale", uid=uid, source_key=key, source=source, data=data, created_by=user)
    status = "связана" if apply else "проверена, без записи"
    return f"Накладная № {pk} → {number}: {status}."


def match_lines(invoice, entry):
    rows = [{**row, "kg": Decimal(row["kg"]), "item_id": str(UUID(row["item_id"]))} for row in entry["lines"]]
    confirmed = sorted((row["lot"], row["name"], row["kg"], row["count"]) for row in rows)
    actual = sorted(
        (int(row["lot_id"]), row["name"], Decimal(row["weight"]), int(row["quantity"]))
        for row in invoice.payload.get("lines", [])
    )
    expected_moves = sorted((row["lot"], row["product"], row["kg"], row["count"], entry["sp55"]) for row in rows)
    actual_moves = sorted(
        (lot, product, -kg, -count, receipt)
        for lot, product, kg, count, receipt in StockMovement.objects.filter(
            document=invoice, kind="sale",
        ).values_list("lot_id", "lot__product__code", "weight", "quantity", "lot__animal__receipt_id")
    )
    if not confirmed or actual != confirmed or actual_moves != expected_moves:
        raise CommandError(f"Накладная № {invoice.pk}: не совпали строки, количества или партии из СП-55.")
    unit_id = str(UUID(entry["unit_id"]))
    return [row | {"kg": str(row["kg"]), "unit_id": unit_id} for row in rows]
