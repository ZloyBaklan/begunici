"""Read-only distribution of confirmed consumption over the covered days."""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .barn_forecast import dates
from .models import BarnFeedDocument


def _reconciliations(barn, start, end, *, recorded_through, active_from):
    weekly_days = set()
    documents = BarnFeedDocument.objects.filter(
        barn=barn, kind__in=("week", "close"), reversal__isnull=True,
        date__range=(start.replace(day=1), recorded_through or end),
    ).order_by("-kind", "date", "pk")  # week before close, including a shared end date
    for doc in documents:
        period_start = date.fromisoformat(doc.payload["start"]) if doc.kind == "week" else doc.date.replace(day=1)
        if active_from is not None:
            period_start = max(period_start, active_from)
        covered = set(dates(period_start, doc.date))
        if doc.kind == "week":
            weekly_days.update(covered)
        else:
            covered -= weekly_days
        intersection = {day for day in covered if start <= day <= end}
        if not intersection:
            continue
        yield intersection, len(covered), doc.payload["lines"]


def reconciled_quantities(barn, start, end, mapping, *, recorded_through=None, active_from=None):
    """Prorate only the requested portion, with weekly confirmations taking precedence."""
    totals = defaultdict(Decimal)
    confirmed_days = set()
    for days, length, lines in _reconciliations(
            barn, start, end, recorded_through=recorded_through, active_from=active_from):
        confirmed_days.update(days)
        for line in lines:
            totals[mapping[line["product"]]] += Decimal(line["amount"]) * len(days) / length
    return totals, confirmed_days


def booked_consumption(barn, start, end, mapping):
    """For complete calendar months, book each measured amount once at close."""
    confirmed = {}
    documents = BarnFeedDocument.objects.filter(
        barn=barn, kind__in=("week", "close"), reversal__isnull=True, date__range=(start, end),
    )
    for doc in documents:
        first = date.fromisoformat(doc.payload["start"]) if doc.kind == "week" else doc.date.replace(day=1)
        for day in dates(max(first, start), doc.date):
            confirmed.setdefault(day, defaultdict(Decimal))
        for line in doc.payload["lines"]:
            confirmed[doc.date][mapping[line["product"]]] += Decimal(line["amount"])
    return confirmed
