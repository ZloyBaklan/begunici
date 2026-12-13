"""Keep stock arithmetic exact even when the displayed unit has recurring fractions."""
from decimal import Decimal
from fractions import Fraction

from django.core.exceptions import ValidationError


ZERO = Fraction(0)
MAX_AMOUNT = Decimal("999999999.999")


def fraction(value=0):
    return Fraction(value)


def displayed(value):
    scaled = Fraction(value) * 1000
    rounded = int(abs(scaled) + Fraction(1, 2))
    return Decimal(-rounded if scaled < 0 else rounded).scaleb(-3)


def checked(value, label):
    if not 0 <= value <= MAX_AMOUNT:
        raise ValidationError(f"{label}: количество должно быть от 0 до {MAX_AMOUNT}.")
    return value


def exact_value(value):
    return str(Fraction(value)) if Fraction(displayed(value)) != value else ""


def read(row, key="amount"):
    return Fraction(row.get(key + "_exact") or row.get(key) or 0)


def write(row, key, value):
    row[key] = format(displayed(value), "f").rstrip("0").rstrip(".")
    exact = exact_value(value)
    if exact:
        row[key + "_exact"] = exact
    else:
        row.pop(key + "_exact", None)
    return row
