"""Read-only feed totals for the farm dashboard, based on the barn map forecast."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from . import barn_forecast, barns
from .models import BarnFeedDocument, FeedProduct
from .packaging import group_map


def consumption_totals(today, *, month=None):
    yesterday = today - timedelta(days=1)
    month = month or today.replace(day=1)
    daily_month = yesterday.replace(day=1)
    mapping = group_map()
    daily, monthly = defaultdict(Decimal), defaultdict(Decimal)
    confirmed = defaultdict(list)
    documents = BarnFeedDocument.objects.filter(
        kind__in=("week", "close"), reversal__isnull=True, date__range=(daily_month, yesterday),
    ).order_by("date", "pk")
    for doc in documents:
        confirmed[doc.barn].append(doc)
        if doc.date >= month:
            for line in doc.payload["lines"]:
                monthly[mapping[line["product"]]] += Decimal(line["amount"])

    has_daily = False
    has_monthly = any(doc.date >= month for docs in confirmed.values() for doc in docs)
    for barn in range(1, 5):
        used_by_day = {}
        start, _ = barn_forecast.live_balance_estimate(
            barn, today, barns.barn_balances(barn, through=yesterday), used_by_day=used_by_day,
        )
        has_monthly |= max(start, month) <= yesterday
        for day, used in used_by_day.items():
            if day >= month:
                for product, amount in used.items():
                    monthly[product] += amount

        daily_docs = confirmed[barn]
        week = next((doc for doc in daily_docs if doc.kind == "week" and doc.date == yesterday), None)
        close = next((doc for doc in daily_docs if doc.kind == "close" and doc.date == yesterday), None)
        if week or close:
            # Reconciliations record a period total, without individual daily amounts.
            doc = week or close
            if week:
                days = (doc.date - date.fromisoformat(doc.payload["start"])).days + 1
            else:
                covered = {day for item in daily_docs if item.kind == "week"
                           for day in barn_forecast.dates(date.fromisoformat(item.payload["start"]), item.date)}
                days = yesterday.day - len(covered)
            if days > 0:
                for line in doc.payload["lines"]:
                    daily[mapping[line["product"]]] += Decimal(line["amount"]) / days
            has_daily = True
        elif start <= yesterday:
            for product, amount in used_by_day.get(yesterday, {}).items():
                daily[product] += amount
            has_daily = True

    return {"daily": daily, "monthly": monthly,
            "has_daily": has_daily, "has_monthly": has_monthly}


def historical_summary(month):
    """Plan by animal-days and dated rations, actual by the same historical feed ledger."""
    end = barns.month_end(month)
    counts = barn_forecast.daily_headcounts(None, month, end)
    rates = barn_forecast.ration_timeline(None, month, end)
    products = []
    for product in FeedProduct.objects.filter(plan_product__isnull=True):
        daily = {day: barn_forecast._ration(groups, rates[day], product.pk)[0]
                 for day, (groups, _) in counts.items()}
        total = sum(daily.values(), Decimal(0))
        products.append({"id": product.pk, "name": product.name, "unit": product.get_unit_display(),
                         "daily": daily[end], "monthly": total, "has_norm": total > 0})
    return products, consumption_totals(end + timedelta(days=1), month=month)
