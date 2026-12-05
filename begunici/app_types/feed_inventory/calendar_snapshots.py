"""Build the feed calendar once, off the request path, by replaying the dated ledger."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from . import barn_forecast, barns
from .barn_reconciled import reconciled_daily
from .models import BarnFeedDocument, BarnFeedPeriod, FeedAudit, FeedCalendarDay, FeedCalendarMonth, FeedCalendarState, FeedProduct
from .packaging import group_map
from .plan import number

PRECISION = Decimal("0.001")
ZERO = Decimal(0)
DAY = timedelta(days=1)


def _decimal_text(value):
    return None if value is None else number(value)


def _rows(products, groups, unclassified, rates, amounts):
    rows = []
    for product in products:
        target, missing = barn_forecast._ration(groups, rates, product.pk)
        actual = amounts.get(product.pk, ZERO).quantize(PRECISION, rounding=ROUND_HALF_UP) if amounts is not None else None
        if not (target or actual):
            continue
        shortage = None
        status = ""
        if actual is not None and (target or not missing):
            shortage = max(ZERO, target - actual)
            if shortage:
                status = "short"
            elif not missing and not unclassified:
                status = "covered"
        rows.append({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                     "plan": _decimal_text(target if target or not missing else None),
                     "actual": _decimal_text(actual), "shortage": _decimal_text(shortage),
                     "status": status, "partial": missing and bool(target)})
    return rows


def _barn_days(barn, start, end, products, mapping):
    counts = barn_forecast.daily_headcounts(barn, start, end)
    rates = barn_forecast.ration_timeline(barn, start, end)
    first = barn_forecast._first_delivery(barn, end)
    confirmed = reconciled_daily(barn, start, end, mapping, active_from=first)
    estimates = {}
    if first is not None:
        # Simulate each interval once. A reconciliation resets the opening balance
        # of the next interval, so projected use never gets counted twice.
        resets = set(BarnFeedDocument.objects.filter(
            barn=barn, kind__in=("week", "close"), reversal__isnull=True, date__range=(start, end),
        ).values_list("date", flat=True))
        boundaries = sorted(resets | {end + DAY})
        last = start - DAY
        for boundary in boundaries:
            eligible = [day for day in counts if max(last + DAY, first) <= day < boundary and day not in confirmed]
            if eligible:
                through = max(eligible)
                barn_forecast.live_balance_estimate(barn, through, barns.barn_balances(barn, through=through),
                                                   include_day=True, used_by_day=estimates)
            last = boundary
    result = {}
    for day, (groups, unclassified) in counts.items():
        if day in confirmed:
            amounts, source = confirmed[day], "reconciled"
        elif first is not None and day >= first:
            amounts, source = estimates.get(day, {}), "estimated"
        else:
            amounts, source = None, "unknown"
        result[day] = {"number": barn, "source": source, "rows": _rows(products, groups, unclassified, rates[day], amounts),
                       "unclassified": unclassified}
    return result, confirmed, estimates


def build_snapshots(start, end):
    products = list(FeedProduct.objects.filter(plan_product__isnull=True))
    mapping = group_map()
    windows = [_barn_days(barn, start, end, products, mapping) for barn in range(1, 5)]
    farm_counts = barn_forecast.daily_headcounts(None, start, end)
    farm_rates = barn_forecast.ration_timeline(None, start, end)
    day_rows = []
    totals = defaultdict(lambda: {"plan": defaultdict(Decimal), "actual": defaultdict(Decimal), "recorded": 0, "days": 0})
    for day, (groups, _) in farm_counts.items():
        key = day.replace(day=1)
        month = totals[key]
        month["days"] += 1
        month["through"] = day
        by_barn = [window[day] for window, _, _ in windows]
        day_rows.append(FeedCalendarDay(day=day, barns=by_barn))
        if any(barn["source"] != "unknown" for barn in by_barn):
            month["recorded"] += 1
        for product in products:
            month["plan"][product.pk] += barn_forecast._ration(groups, farm_rates[day], product.pk)[0]
        for _, confirmed, estimated in windows:
            for pk, amount in confirmed.get(day, estimated.get(day, {})).items():
                month["actual"][pk] += amount
    month_rows = []
    for month, values in totals.items():
        covered_days = values["recorded"]
        rows = []
        for product in products:
            target, actual = values["plan"][product.pk], values["actual"][product.pk]
            if target or actual:
                rows.append({"name": product.name, "unit": product.get_unit_display(),
                             "plan": number(target), "actual": number(actual) if covered_days else None,
                             "plan_daily": number(target / values["days"]),
                             "actual_daily": number(actual / covered_days) if covered_days else None})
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
