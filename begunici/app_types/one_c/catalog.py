from decimal import Decimal
from uuid import UUID

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from begunici.app_types.feed_inventory.models import FeedProduct
from begunici.app_types.vet_inventory.models import VetProduct

from .models import FAMILIES, Item, SyncState
from .permissions import require_one_c

CATALOG_FIELDS = ("name", "code", "group", "unit", "unit_code", "unit_uid", "active")
UNIT_FIELDS = ("unit", "unit_code", "unit_uid")


def active_items():
    return Item.objects.filter(active=True, group__in=FAMILIES.values())


def products():
    return {"feed": FeedProduct.objects.order_by("name", "pk").in_bulk(),
            "vet": VetProduct.objects.active().order_by("name", "pk").in_bulk()}


def lookup(item, available):
    if not item.active or FAMILIES.get(item.family) != item.group:
        return None
    product = available.get(item.family, {}).get(item.local_id)
    return product if product is not None and product.unit == item.local_unit else None


def lock_state():
    return SyncState.objects.select_for_update().get_or_create(pk=1)[0]


def catalog_date(stamp):
    try:
        dt = parse_datetime(stamp)
    except (ValueError, OverflowError):
        dt = None
    if dt is None:
        return None
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


def catalog_plan(rows):
    existing = Item.objects.in_bulk([UUID(r["uid"]) for r in rows])
    counts = dict(new=0, updated=0, unchanged=0, disabled=0, reset=0, feed=0, vet=0)
    creates, updates, changes = [], [], []
    for row in rows:
        key = UUID(row["uid"])
        card = existing.get(key)
        if row["active"]:
            if row.get("group") not in FAMILIES.values():
                continue
            counts["feed" if row["group"] == FAMILIES["feed"] else "vet"] += 1
        elif not card or not card.active or card.group not in FAMILIES.values():
            continue
        if not card:
            card = Item(**row)
            creates.append(card)
            counts["new"] += 1
            action = "Новая"
        else:
            changed = [key for key, val in row.items() if key != "uid" and str(getattr(card, key)) != str(val)]
            if not changed:
                counts["unchanged"] += 1
                continue
            action = "Изменена" if row["active"] else "Отключена"
            counts["updated" if row["active"] else "disabled"] += 1
            if card.family and ("group" in changed or set(UNIT_FIELDS).intersection(changed) or not row["active"]):
                counts["reset"] += 1
                action += " · связь снята"
                clear_link(card)
            for key in changed:
                setattr(card, key, row[key])
            card.revision += 1
            updates.append(card)
        changes.append(dict(uid=str(card.uid), code=card.code, name=card.name, group=card.group,
                            unit=card.unit, revision=card.revision, action=action))
    return counts, changes, creates, updates


def save_catalog(creates, updates, stamp, state):
    dt = catalog_date(stamp)
    if state.catalog_date and dt and dt < state.catalog_date:
        raise ValidationError("Эта выгрузка старше уже загруженной номенклатуры.")
    Item.objects.bulk_create(creates, batch_size=500)
    Item.objects.bulk_update(updates, [*CATALOG_FIELDS, "family", "local_id", "local_unit",
                                      "local_quantity", "xml_quantity", "revision"], batch_size=300)
    if dt:
        state.catalog_date = dt
        state.save(update_fields=["catalog_date"])


def clear_link(card):
    card.family, card.local_id, card.local_unit = "", None, ""
    card.xml_quantity = card.local_quantity = Decimal(1)


def _ratio(raw):
    field = forms.DecimalField(max_digits=16, decimal_places=6, min_value=Decimal("0.000001"))
    try:
        return field.clean(str(raw).strip().replace(",", "."))
    except ValidationError:
        raise ValidationError("Укажите положительные количества, до 6 знаков после запятой.")


@transaction.atomic
def link(user, uid, data):
    require_one_c(user)
    lock_state()
    card = active_items().select_for_update().filter(pk=uid).first()
    if not card or str(card.revision) != data.get("revision"):
        raise ValidationError("Карточка изменилась. Обновите список и повторите выбор.")
    target = data.get("target", "")
    clear_link(card)
    if target == "skip":
        card.family = "skip"
    elif target != "clear":
        family, _, pk = target.partition(":")
        if FAMILIES.get(family) != card.group:
            raise ValidationError(f"Выберите позицию сервиса из группы «{card.group}».")
        if not pk.isascii() or not pk.isdecimal() or len(pk) > 18:
            raise ValidationError("Выберите позицию сервиса.")
        product = products().get(family, {}).get(int(pk))
        if not product or not card.unit:
            raise ValidationError("Проверьте позицию склада и единицу 1С.")
        card.family, card.local_id, card.local_unit = family, product.pk, product.unit
        card.xml_quantity = _ratio(data.get("xml_quantity"))
        card.local_quantity = _ratio(data.get("local_quantity"))
    card.revision += 1
    card.changed_by = user
    card.save()
    return card
