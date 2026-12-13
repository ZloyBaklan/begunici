"""Re-express current quantities without changing their historical documents."""
from dataclasses import dataclass
from collections import defaultdict
from decimal import Decimal

from .models import VetProduct, VetVersion
from . import quantities as q


@dataclass(frozen=True)
class UnitConversion:
    old: VetProduct
    new: VetProduct
    numerator: Decimal
    denominator: Decimal

    def quantity(self, value):
        converted = q.fraction(value) * q.fraction(self.numerator) / q.fraction(self.denominator)
        return q.checked(converted, f"{self.old.name}: количество в новой единице")

    def line(self, line, *, receipt=False):
        from .services import number

        quantity = q.read(line)
        packages = Decimal(line["packages"])
        size = self.quantity(q.read(line, "package_size")) or None
        if receipt and not size and not packages and self.piece_to_content and quantity > 0:
            if quantity.denominator == 1:
                packages = Decimal(quantity.numerator)
                size = self.quantity(1)
        converted = {
            **line, "product": self.new.pk, "name": self.new.name, "unit": self.new.get_unit_display(),
            "packages": number(packages),
        }
        q.write(converted, "amount", self.quantity(quantity))
        converted.pop("package", None)
        if size:
            q.write(converted, "package_size", size)
        else:
            converted.pop("package_size", None)
            converted.pop("package_size_exact", None)
        return converted

    @property
    def piece_to_content(self):
        return self.old.unit == "pcs" and self.new.unit in {"g", "ml", "kg", "l"}


def load_conversions():
    rows = VetVersion.objects.filter(
        document__kind="unit_change", payload__conversion__isnull=False,
    ).values_list("payload", flat=True)
    entries = [(p["previous_product"], p["product"], p["conversion"]) for p in rows]
    products = VetProduct.objects.in_bulk({pk for old, new, _ in entries for pk in (old, new)})
    return {
        old: UnitConversion(products[old], products[new], Decimal(data["numerator"]), Decimal(data["denominator"]))
        for old, new, data in entries
    }


def chain(product_id, conversions):
    while product_id in conversions:
        conversion = conversions[product_id]
        yield conversion
        product_id = conversion.new.pk


def project_lines(lines, conversions, *, receipt=False):
    result = []
    for line in lines:
        for conversion in chain(line["product"], conversions):
            line = conversion.line(line, receipt=receipt)
        result.append(line)
    return result


def project_totals(amounts, conversions):
    result = defaultdict(q.fraction)
    for pk, amount in amounts.items():
        for step in chain(pk, conversions):
            amount *= q.fraction(step.numerator) / q.fraction(step.denominator)
            pk = step.new.pk
        result[pk] += amount
    return result
