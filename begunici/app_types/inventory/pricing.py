from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.forms import DecimalField

from .models import Product


HEAD = "head"
PRICE_LABELS = {**dict(Product.PriceUnit.choices), HEAD: "гол."}
_invoice_price = DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False)


def _priced_line(price, unit, weight, quantity):
    basis = weight if unit == Product.PriceUnit.KG else quantity
    total = None
    if price is not None and weight not in (None, ""):
        total = (price * Decimal(basis)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"unit_price": format(price, ".2f") if price is not None else None, "price_unit": unit,
            "line_total": str(total) if total is not None else None}


def line_price(product, weight, quantity):
    """Return JSON-safe values captured when a document version is formed."""
    price = product.unit_price
    if product.category == "live" or price is None:
        return {"unit_price": None, "price_unit": None, "line_total": None}

    return _priced_line(price, product.price_unit, weight, quantity)


def invoice_price_defaults(product, saved):
    # Keep the unit together with the saved price, even if the catalogue changes.
    live = product.category == "live"
    unit = saved.get("price_unit") or (HEAD if live else product.price_unit)
    return saved.get("unit_price", None if live else product.unit_price), unit


def invoice_line_price(product, weight, quantity, item, saved):
    default_price, default_unit = invoice_price_defaults(product, saved)
    unit = item.get("price_unit") or default_unit
    allowed = (HEAD, Product.PriceUnit.KG) if product.category == "live" else (default_unit,)
    if unit not in allowed:
        raise ValidationError(f"{product.name}: проверьте единицу цены.")
    raw = item.get("unit_price", default_price)
    try:
        price = _invoice_price.clean(str(raw).strip().replace(",", ".") if raw is not None else None)
    except ValidationError:
        raise ValidationError(f"{product.name}: укажите неотрицательную цену с точностью до копеек.") from None
    return _priced_line(price, unit, weight, quantity)
