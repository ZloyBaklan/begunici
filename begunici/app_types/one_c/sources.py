from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from begunici.app_types.animals.models import ActNumber
from begunici.app_types.feed_inventory.models import FeedDocument
from begunici.app_types.inventory.models import Document, Order, Product, StockLot
from begunici.app_types.vet_inventory.models import VetDocument

from .forms import row_limit
from .identities import supplier_key

UNITS = {
    "кг": ("166", "кг"), "л": ("112", "л"), "шт.": ("796", "шт"),
    "шт": ("796", "шт"), "г": ("163", "г"), "мл": ("111", "мл"),
}
FEED_KINDS = {
    "feed-consume": ("consume",), "feed-transfer": ("transfer", "barn_return"),
    "feed-writeoff": ("writeoff",), "feed-receipt": ("receipt",),
}
EXPORT_BY_SOURCE = {
    "feed-consume": "consume", "feed-transfer": "transfer", "feed-writeoff": "writeoff",
    "feed-receipt": "supplier", "vet-receipt": "supplier", "vet-writeoff": "writeoff",
    "prices": "prices", "order": "customer", "sale": "sale", "sp55": "production",
}


def source_key(source_type, obj):
    key = f"{source_type}:{obj.pk}"
    return f"{key}:{obj.revision}" if source_type == "prices" else key


def source_types(operation):
    return {
        "writeoff": ("feed-writeoff", "vet-writeoff"),
        "supplier": ("feed-receipt", "vet-receipt"),
    }.get(operation.key, (operation.source,) if operation.source else ())


def candidates(source_type, query=""):
    if source_type in FEED_KINDS:
        rows = FeedDocument.objects.filter(kind__in=FEED_KINDS[source_type], state="posted")
    elif source_type.startswith("vet-"):
        rows = VetDocument.objects.filter(kind=source_type[4:], state="posted")
    elif source_type in {"sale", "sp55"}:
        rows = Document.objects.filter(kind="invoice" if source_type == "sale" else "sp55", state="confirmed")
    elif source_type == "order":
        rows = Order.objects.exclude(state="closed")
        return rows.filter(Q(customer__icontains=query) | Q(pk=query)) if query.isdecimal() and len(query) < 10 else (
            rows.filter(customer__icontains=query) if query else rows
        )
    elif source_type == "prices":
        return Product.objects.filter(unit_price__isnull=False, name__icontains=query)
    else:
        raise ValueError(source_type)
    if query:
        condition = Q(number__icontains=query)
        if query.isdecimal() and len(query) < 10:
            condition |= Q(pk=int(query))
        if source_type.endswith("receipt"):
            condition |= Q(order__supplier__icontains=query)
        if source_type == "sale":
            condition |= Q(payload__customer__icontains=query)
        rows = rows.filter(condition)
    return rows.order_by("-date", "-pk")


def snapshot_row(name, amount="", unit="", price="", total=""):
    code, label = UNITS.get(unit, ("", ""))
    return {"name": name, "quantity": str(amount) if amount is not None else "",
            "source_unit": unit, "unit_code": code, "unit_name": label,
            "price": str(price) if price is not None else "", "total": str(total) if total is not None else ""}


def saved_number(source_type, obj):
    series = {"sp55": "sp55", "feed-writeoff": "feed_writeoff", "vet-writeoff": "vet_writeoff"}.get(source_type)
    if series:
        entry = ActNumber.objects.filter(source_type=series, source_key=str(obj.pk), act_date=obj.date).first()
        if entry:
            return entry.number
    return obj.number


def display(source_type, obj):
    if source_type == "prices":
        return obj.name, None, ""
    if source_type == "order":
        return f"Заявка № {obj.pk}: {obj.customer}", timezone.localtime(obj.created_at).date(), reverse("inventory:order", args=[obj.pk])
    namespace = "feed_inventory" if source_type.startswith("feed-") else (
        "vet_inventory" if source_type.startswith("vet-") else "inventory"
    )
    number = saved_number(source_type, obj) or obj.pk
    return f"{obj.get_kind_display()} № {number}", obj.date, reverse(f"{namespace}:document", args=[obj.pk])


def take_snapshot(source_type, obj):
    label, date, href = display(source_type, obj)
    result = {"label": label, "href": href, "rows": [], "schema": 2, "revision": getattr(obj, "revision", None)}
    header = result["header"] = {"date": date.isoformat() if date else timezone.localdate().isoformat()}
    if source_type == "prices":
        if obj.price_unit not in {"kg", "pcs"}:
            raise ValidationError("У позиции нет единицы, за которую указана цена.")
        result["rows"] = [snapshot_row(obj.name, unit=obj.get_price_unit_display(), price=obj.unit_price)
                          | {"local_key": f"product:{obj.pk}"}]
        result["info"] = f"Цена указана за {obj.get_price_unit_display()}."
    elif source_type == "order":
        header["partner_name"] = obj.customer
        for item in obj.lines.select_related("product").order_by("pk"):
            use_weight = item.weight and not item.quantity
            use_count = item.quantity and not item.weight
            result["rows"].append(snapshot_row(item.product.name, item.weight if use_weight else (
                item.quantity if use_count else ""
            ), "кг" if use_weight else ("шт." if use_count else "")) | {
                "local_key": f"product:{item.product_id}", "weight": str(item.weight), "count": item.quantity,
            })
        result["info"] = "Цена и состав счёта должны соответствовать согласованным условиям."
    elif source_type.startswith(("feed-", "vet-")):
        version = obj.versions.first()
        if not version:
            raise ValidationError("У исходного документа нет сохранённой версии.")
        result["revision"] = version.number
        payload = version.payload
        family = source_type.partition("-")[0]
        result["rows"] = [
            snapshot_row(row["name"], row["amount"], row["unit"])
            | {"local_key": f"{family}:{row['product']}" if row.get("product") else ""}
            for row in payload.get("lines", [])
        ]
        header["comment"] = payload.get("note", "")
        if obj.kind == "receipt":
            header["partner_name"] = obj.order.supplier if obj.order_id else ""
            header["incoming_number"] = obj.number
            header["incoming_date"] = header["date"]
            result["supplier_key"] = supplier_key(header["partner_name"])
        else:
            header["number"] = saved_number(source_type, obj)
        if source_type == "feed-transfer":
            barn_doc = getattr(obj, "barn_document", None)
            if not barn_doc:
                raise ValidationError("У перемещения нет связи с овчарней.")
            barn = f"Овчарня {barn_doc.barn}"
            src, dest = ("Основной склад", barn) if obj.kind == "transfer" else (barn, "Основной склад")
            header.update(warehouse_name=src, destination_name=dest)
            center_key, barn_key = "warehouse:central", f"warehouse:barn:{barn_doc.barn}"
            if obj.kind == "barn_return":
                center_key, barn_key = barn_key, center_key
            result["warehouses"] = {"warehouse": center_key, "destination": barn_key}
    else:
        header["number"] = obj.number
        if source_type == "sp55":
            header["number"] = saved_number(source_type, obj)
            outputs = [row for row in obj.payload.get("outputs", []) if not row.get("rejected")]
            codes = {row["product"] for row in outputs if isinstance(row.get("product"), str)}
            product_ids = dict(Product.objects.filter(code__in=codes).values_list("code", "pk"))
            for row in outputs:
                product = row.get("product")
                product_id = product if isinstance(product, int) else product_ids.get(product)
                result["rows"].append(snapshot_row(row["name"], row["weight"], "кг") | {
                    "local_key": f"product:{product_id}" if product_id else "",
                })
            result["info"] = "Взята масса годной продукции из СП-55, без брака."
        else:
            header["partner_name"] = obj.payload.get("customer", "")
            lot_products = dict(StockLot.objects.filter(
                pk__in=[row["lot_id"] for row in obj.payload.get("lines", []) if row.get("lot_id")],
            ).values_list("pk", "product_id"))
            for row in obj.payload.get("lines", []):
                price_unit = row.get("price_unit")
                unit = {"kg": "кг", "pcs": "шт."}.get(price_unit, "")
                quantity = {"kg": row.get("weight"), "pcs": row.get("quantity")}.get(price_unit, "")
                result["rows"].append(snapshot_row(
                    row["name"], quantity, unit, row.get("unit_price"), row.get("line_total"),
                ) | {
                    "weight": row.get("weight"), "count": row.get("quantity"),
                    "local_key": f"product:{lot_products[row['lot_id']]}" if row.get("lot_id") in lot_products else "",
                })
    if not result["rows"]:
        raise ValidationError("В исходном документе нет строк для выгрузки.")
    limit = row_limit(EXPORT_BY_SOURCE[source_type], linked=True)
    if len(result["rows"]) > limit:
        raise ValidationError(f"В документе больше {limit} строк. Такая выгрузка пока не поддерживается.")
    return result


def source_current(document, *, lock=False):
    if not document.origin_key:
        return True
    if document.source.get("schema") != 2:
        return False
    source_type, pk, *_ = document.origin_key.split(":")
    rows = candidates(source_type)
    if lock:
        rows = rows.select_for_update()
    obj = rows.filter(pk=pk).first()
    if obj is None:
        return False
    if source_type == "order":
        try:
            snapshot = take_snapshot(source_type, obj)
        except ValidationError:
            return False
        return snapshot["rows"] == document.source["rows"] and snapshot["header"] == document.source["header"]
    if source_type != "prices" and obj.date.isoformat() != document.source["header"]["date"]:
        return False
    if source_type.startswith(("feed-", "vet-")):
        if obj.kind == "receipt" and (
            obj.number != document.source["header"]["incoming_number"]
            or (obj.order.supplier if obj.order_id else "") != document.source["header"]["partner_name"]
        ):
            return False
        return obj.versions.values_list("number", flat=True).first() == document.source["revision"]
    return obj.revision == document.source["revision"]

