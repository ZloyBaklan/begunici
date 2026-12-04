"""Read-only distribution of confirmed consumption over the covered days."""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .barn_forecast import dates
from .models import BarnFeedDocument


def reconciled_quantities(barn, start, end, mapping, *, recorded_through=None, active_from=None):
    """Prorate only the covered days requested, with weekly confirmations taking precedence."""
    totals = defaultdict(Decimal)
    confirmed_days, weekly_days = set(), set()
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
        confirmed_days.update(intersection)
        for line in doc.payload["lines"]:
            totals[mapping[line["product"]]] += Decimal(line["amount"]) * len(intersection) / len(covered)
    return totals, confirmed_days
