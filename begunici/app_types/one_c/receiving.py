"""Import receipts through the same accounting commands as manual entry."""
import re
from datetime import timedelta
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F

from begunici.app_types.feed_inventory import services as feed
from begunici.app_types.feed_inventory.models import FeedDocument, FeedProduct
from begunici.app_types.inventory.validation import amount, rows
from begunici.app_types.vet_inventory import services as vet
from begunici.app_types.vet_inventory.models import VetDocument, VetProduct

from .permissions import require_one_c


_NOTE = "Автоматическое поступление из 1С"
_WINDOW = timedelta(days=7)


def _ledger(family):
    if family == "feed":
        return feed, FeedDocument, FeedProduct.objects.all()
    if family == "vet":
        return vet, VetDocument, VetProduct.objects.active()
    raise ValidationError("Принимать из 1С можно только корма и ветпрепараты.")


def _quantity(value, label, *, allow_zero=False):
    # XML decimal fields may have more trailing zeroes than the ledger accepts.
    raw = str(value).strip().replace(",", ".")
    if re.fullmatch(r"\d+\.\d+", raw):
        raw = raw.rstrip("0").rstrip(".")
    return amount(raw, label, allow_zero=allow_zero)


def prepare_lines(family, lines):
    """Amounts are already in local stock units. Never round a partial pack up."""
    service, _, products = _ledger(family)
    rows(lines, maximum=200)
    try:
        ids = [int(str(line["product"])) for line in lines]
    except (ValueError, KeyError):
        raise ValidationError("Укажите карточку для каждой строки.")
    cards = products.in_bulk({pk for pk in ids if 0 < pk < 2**63})
    result = []
    for pk, line in zip(ids, lines):
        product = cards.get(pk)
        if not product:
            raise ValidationError("Позиция не найдена или больше не используется. Проверьте соответствие.")
        quantity = _quantity(line.get("amount"), product.name)
        packs = _quantity(line.get("packages") or 0, "Упаковки", allow_zero=True)
        if packs != packs.to_integral_value():
            raise ValidationError(f"{product.name}: число упаковок должно быть целым.")

        row = {"product": pk, "amount": quantity}
        if family == "vet":
            size = product.exact_package_size or product.package_size
            if size and not packs:
                ratio = Fraction(quantity) / Fraction(size)
                if ratio.denominator != 1:
                    raise ValidationError(f"{product.name}: количество не делится на фасовку. Проверьте единицы и коэффициент.")
                packs = ratio.numerator
        elif product.package and product.package_weight and product.unit == "kg":
            inferred, remainder = divmod(quantity, product.package_weight)
            if packs and (remainder or packs != inferred):
                raise ValidationError(f"{product.name}: количество не соответствует весу упаковки.")
            if not remainder:
                packs = inferred
                row["unit_amount"] = product.package_weight
        row["packages"] = packs
        result.append(row)
    return service.normalize_lines(result)


@transaction.atomic
def receive(user, family, day, number, supplier, lines, token):
    """The unique token is shared by the generated order and its one receipt."""
    require_one_c(user)
    service, _, _ = _ledger(family)
    if family == "vet":
        vet.lock(user, allow_receiving=True)
    else:
        feed.lock(user)
    clean = prepare_lines(family, lines)
    day = service.valid_date(day)
    number = service.text(number, "Номер накладной", 100)
    supplier = service.text(supplier, "Поставщик", 200)
    order = service.create_order(user, supplier, _NOTE, clean, token)
    if order.note != _NOTE or order.supplier != supplier or order.lines != clean:
        raise ValidationError("По этому идентификатору уже есть другая заявка. Проверьте поступление.")
    document = service.create_document(user, "receipt", day, number, clean, _NOTE, token, order_id=order.pk)
    if (document.kind, document.order_id, document.number, document.date) != ("receipt", order.pk, number, day):
        raise ValidationError("По этому идентификатору уже есть другой документ. Проверьте поступление.")
    return service.confirm_document(user, document.pk, document.revision)


def _key(value):
    return re.sub(r"[\W_]", "", str(value or "").casefold())


def invoice_number(value):
    key = re.sub(r"(?<!\d)0+(?=\d)", "", _key(value))
    return "" if key in {"бн", "безномера", "0"} else key


def manual_risk(family, day, number, supplier, lines):
    """Warn about a nearby manual receipt, including several deliveries booked together."""
    _, model, _ = _ledger(family)
    candidates = model.objects.filter(
        kind="receipt", state__in=["posted", "draft"], date__range=(day - _WINDOW, day + _WINDOW),
    ).exclude(order__note=_NOTE, order__token=F("token")).select_related("order").prefetch_related("movements")
    amounts = {int(line["product"]): _quantity(line["amount"], "Количество") for line in lines}
    invoice, partner = invoice_number(number), _key(supplier)
    best = None
    for doc in candidates:
        same_partner = bool(partner and doc.order_id and partner == _key(doc.order.supplier))
        same_number = bool(invoice and invoice == invoice_number(doc.number))
        reason = ""
        if same_number and (same_partner or doc.date == day):
            reason = "совпадает номер"
        else:
            for movement in doc.movements.all():
                quantity = amounts.get(movement.product_id)
                if not quantity:
                    continue
                if movement.amount == quantity:
                    reason = "совпадают позиция и количество"
                    break
                if movement.amount > quantity and movement.amount % quantity == 0:
                    reason = "возможно, несколько поставок внесены одной накладной"
                elif same_number or (same_partner and doc.date == day):
                    reason = "совпадает позиция, количество отличается"
        if reason:
            rank = (same_number, doc.date == day, same_partner, -abs((doc.date - day).days))
            if best is None or rank > best[0]:
                state = "Черновик ручной накладной" if doc.state == "draft" else "Ручная накладная"
                best = rank, f"{state} № {doc.number or doc.pk} от {doc.date:%d.%m.%Y} — {reason}."
    return best[1] if best else ""
