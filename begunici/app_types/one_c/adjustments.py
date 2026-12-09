from decimal import Decimal
from collections import Counter

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse

from .enterprise import book_amount, line_amount
from .models import AdjustmentReview, ExportDocument


ADJUSTMENT_KINDS = {"surplus": "writeoff", "writeoff": "surplus"}


def inventory_chain(document):
    root = document.root_id or document.pk
    return ExportDocument.objects.filter(kind="counts").filter(Q(pk=root) | Q(root_id=root))


def inventory_parent(adjustment, *, lock=False):
    pk = adjustment.origin_key.partition(":")[2]
    parent = ExportDocument.objects.filter(pk=pk, kind="counts").only("pk", "root_id").first()
    if not parent:
        return None
    if lock:
        ExportDocument.objects.select_for_update().only("pk").get(pk=parent.root_id or parent.pk)
    return inventory_chain(parent).order_by("-pk").defer("xml").first()


def adjustment_documents(counts, kind):
    # Older releases used the revision's PK instead of the inventory operation's root PK.
    keys = [f"inventory:{pk}" for pk in inventory_chain(counts).values_list("pk", flat=True)]
    return list(ExportDocument.objects.filter(kind=kind, source_key__in=keys).only("pk")[:2])


def latest_adjustment(root):
    return root.corrections.order_by("-pk").defer("xml").first() or root


def same_adjustment(left, right):
    def meaning(source):
        balance_rows = Counter()
        for row in source["rows"]:
            initial = row["initial"]
            balance_rows[(
                initial["item_id"], initial["unit_id"], initial["stock_type"], initial["account"],
                Decimal(row["quantity"]), Decimal(row["price"]), Decimal(row["total"]),
            )] += 1
        header = source["header"]
        inv = source["inventory"]
        key = (inv["uid"], inv["date"], inv.get("time") or "00:00:00", inv["number"],
               header["org_id"], header["warehouse_id"])
        return key, balance_rows
    return meaning(left) == meaning(right)


def was_prepared(document):
    root = document.root if document.root_id else document
    return bool(root.prepared_at or root.corrections.filter(prepared_at__isnull=False).exists())


def has_reviewed_movement(document):
    return AdjustmentReview.objects.filter(adjustment_id=document.root_id or document.pk).exists()


def opposite_movements(counts, kind, source):
    """Find already issued opposite movements for these positions, including archived revisions."""
    items = {str(row["initial"]["item_id"]): row["name"] for row in source["rows"]}
    keys = [f"inventory:{pk}" for pk in inventory_chain(counts).values_list("pk", flat=True)]
    roots = ExportDocument.objects.filter(kind=ADJUSTMENT_KINDS[kind], source_key__in=keys)
    roots = roots.values_list("pk", flat=True)
    earlier = ExportDocument.objects.filter(prepared_at__isnull=False).filter(
        Q(pk__in=roots) | Q(root_id__in=roots),
    ).order_by("-pk").defer("xml")
    movements = {}
    for edition in earlier:
        root = edition.root_id or edition.pk
        for line in edition.data.get("lines", []):
            item = str(line.get("item_id", ""))
            if item in items:
                movements.setdefault((root, item), {
                    "kind": kind, "root": root, "item": item, "name": items[item], "earlier": edition,
                    "number": edition.data.get("header", {}).get("number") or str(edition.pk),
                })
    reviewed = {
        (root, str(uid)) for root, uid in AdjustmentReview.objects.filter(
            adjustment_id__in={root for root, _ in movements}, item_uid__in=items,
        ).values_list("adjustment_id", "item_uid")
    }
    return [movement for key, movement in movements.items() if key not in reviewed]


def adjustment_source(document, kind):
    head = document.data["header"]
    header = {k: v for k, v in head.items() if k.startswith(("warehouse_", "org_"))}
    header.update(basis=f"Инвентаризация № {head['number']} от {head['date']}", date=head["date"], time=head.get("time"))
    sign = 1 if kind == "surplus" else -1
    result = {
        "label": header["basis"], "href": reverse("one_c:document", args=[document.pk]),
        "rows": [], "header": header,
        "inventory": {"uid": str(document.exchange_uid), **{k: head.get(k) for k in ("date", "time", "number")}},
    }
    for row in document.data["lines"]:
        delta = (Decimal(row["quantity"]) - Decimal(row["book_quantity"])) * sign
        if delta <= 0:
            continue
        total = (line_amount(row) - book_amount(row)) * sign
        if total < 0:
            raise ValidationError(f'{row["item_name"]}: стоимость и количество расходятся по направлению. Проверьте пересчёт.')
        result["rows"].append({
            "name": row["item_name"], "quantity": str(delta), "source_unit": row["unit_name"], "unit_code": row["unit_code"],
            "unit_name": row["unit_name"], "price": str(row["price"]), "total": str(total),
            "initial": {key: value for key, value in row.items() if key.startswith(("item_", "unit_"))}
            | {"stock_type": row["stock_type"], "account": row["account"], "sum_reason": "Расхождение по инвентаризации"},
        })
    if not result["rows"]:
        raise ValidationError("В этой инвентаризации нет таких расхождений.")
    return result
