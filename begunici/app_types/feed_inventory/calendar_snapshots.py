"""Build the feed calendar once, off the request path, by replaying the dated ledger."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from . import barn_forecast
from .barn_reconciled import booked_consumption
from .models import BarnFeedDocument, BarnFeedPeriod, FeedAudit, FeedCalendarDay, FeedCalendarMonth, FeedCalendarState, FeedProduct
from .packaging import group_map
from .plan import number

ZERO = Decimal(0)
DAY = timedelta(days=1)


def _decimal_text(value):
    return None if value is None else number(value)


def barn_days(barn, start, end, products, mapping):
    days, _ = barn_forecast.daily_stock(barn, start, end, [p.pk for p in products], mapping)
    confirmed = booked_consumption(barn, start, end, mapping)
    result = {}
    for day, data in days.items():
        tracked = data["tracked"]
        rows = []
        estimated = {}
        for product in products:
            line = data["rows"][product.pk]
            target, missing = line["plan"], line["missing"]
            if not (target or line["opening"] or confirmed.get(day, {}).get(product.pk)):
                continue
            status = ""
            if tracked and target:
                if line["shortage"]:
                    status = "short"
                elif not missing and not data["unclassified"]:
                    status = "covered"
            rows.append({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                         "plan": _decimal_text(target if target or not missing else None),
                         **{key: _decimal_text(line[key]) for key in ("opening", "remaining", "shortage")},
                         "status": status, "partial": missing and bool(target)})
            if tracked:
                estimated[product.pk] = line["used"]
        source = "unknown" if not tracked else "reconciled" if day in confirmed else "estimated"
        result[day] = {
            "block": {"number": barn, "source": source, "rows": rows, "unclassified": data["unclassified"]},
            "groups": data["groups"], "usage": confirmed.get(day, estimated),
        }
    return result


def build_snapshots(start, end):
    products = list(FeedProduct.objects.filter(plan_product__isnull=True))
    mapping = group_map()
    windows = [barn_days(barn, start, end, products, mapping) for barn in range(1, 5)]
    farm_counts = barn_forecast.daily_headcounts(None, start, end)
    farm_rates = barn_forecast.ration_timeline(None, start, end)
    day_rows = []
    totals = defaultdict(lambda: {
        "plan": defaultdict(Decimal), "actual": defaultdict(Decimal), "shortage": defaultdict(Decimal),
        "unassigned": defaultdict(Decimal), "recorded": 0,
    })
    for day, (groups, _) in farm_counts.items():
        key = day.replace(day=1)
        month = totals[key]
        month["through"] = day
        by_barn = [window[day]["block"] for window in windows]
        unassigned = {key: count - sum(window[day]["groups"][key] for window in windows)
                      for key, count in groups.items()}
        day_rows.append(FeedCalendarDay(day=day, barns=by_barn))
        if any(barn["source"] != "unknown" for barn in by_barn):
            month["recorded"] += 1
        for product in products:
            month["plan"][product.pk] += barn_forecast._ration(groups, farm_rates[day], product.pk)[0]
            month["unassigned"][product.pk] += barn_forecast._ration(unassigned, farm_rates[day], product.pk)[0]
        for barn in by_barn:
            for row in barn["rows"]:
                month["shortage"][row["product"]] += Decimal(row["shortage"] or 0)
        for window in windows:
            for pk, amount in window[day]["usage"].items():
                month["actual"][pk] += amount
    month_rows = []
    for month, values in totals.items():
        covered_days = values["recorded"]
        rows = []
        for product in products:
            target, actual = values["plan"][product.pk], values["actual"][product.pk]
            if target or actual:
                rows.append({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                             "unassigned": number(values["unassigned"][product.pk]),
                             "shortage": number(values["shortage"][product.pk]) if covered_days else None,
                             "plan": number(target), "actual": number(actual) if covered_days else None})
        month_rows.append(FeedCalendarMonth(month=month, through=values["through"], recorded_days=covered_days, rows=rows))
    return day_rows, month_rows


def refresh_calendar(today=None):
    """Return whether a fresh version was published. Readers keep the last complete version."""
    today = today or timezone.localdate()
    end = today - DAY
    state, _ = FeedCalendarState.objects.get_or_create(pk=1)
    if state.built_through:
        candidates = [state.built_through + DAY]
        if state.dirty_from:
            candidates.append(state.dirty_from)
    else:
        first_delivery = BarnFeedDocument.objects.order_by("date").values_list("date", flat=True).first()
        first_period = BarnFeedPeriod.objects.order_by("month").values_list("month", flat=True).first()
        first_norm = FeedAudit.objects.filter(action="Изменены нормы потребления").order_by("created_at").values_list("created_at", flat=True).first()
        candidates = [item for item in (end, first_delivery, first_period, state.dirty_from,
                                        timezone.localdate(first_norm) if first_norm else None) if item is not None]
    start = min(candidates)
    if start > end:
        return False

    days, months = build_snapshots(start.replace(day=1), end)
    with transaction.atomic():
        locked = FeedCalendarState.objects.select_for_update().get(pk=1)
        if locked.revision != state.revision or locked.built_through != state.built_through:
            return False
        FeedCalendarDay.objects.bulk_create(days, update_conflicts=True, unique_fields=["day"], update_fields=["barns"], batch_size=200)
        FeedCalendarMonth.objects.bulk_create(months, update_conflicts=True, unique_fields=["month"],
                                             update_fields=["rows", "through", "recorded_days"], batch_size=100)
        locked.built_through = end
        if locked.dirty_from and locked.dirty_from <= end:
            locked.dirty_from = None
        locked.save(update_fields=["built_through", "dirty_from"])
    return True
