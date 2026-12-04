"""Daily ration and stock-based consumption for the calendar on the dashboard."""
from calendar import Calendar
from decimal import Decimal, ROUND_HALF_UP

from begunici.app_types.animals.feed_plan import MONTH_NAMES

from . import barn_forecast, barns
from .barn_reconciled import reconciled_quantities
from .models import FeedProduct
from .packaging import group_map

PRECISION = Decimal("0.001")


def _day_comparison(barn, day, through, products, mapping):
    groups, unclassified = barn_forecast.daily_headcounts(barn, day, day)[day]
    rates = barn_forecast.ration_timeline(barn, day, day)[day]
    first_delivery = barn_forecast._first_delivery(barn, through)
    amounts, confirmed = reconciled_quantities(
        barn, day, day, mapping, recorded_through=through, active_from=first_delivery,
    )
    if confirmed:
        source = "reconciled"
    elif first_delivery is not None and first_delivery <= day:
        source = "estimated"
        used_by_day = {}
        stock = barns.barn_balances(barn, through=day)
        barn_forecast.live_balance_estimate(barn, day, stock, include_day=True, used_by_day=used_by_day)
        amounts = used_by_day.get(day, {})
    else:
        source = "unknown"

    rows = []
    for product in products:
        target, missing = barn_forecast._ration(groups, rates, product.pk)
        actual = amounts.get(product.pk, Decimal(0)).quantize(PRECISION, rounding=ROUND_HALF_UP) if source != "unknown" else None
        if not (target or actual):
            continue
        shortage = None
        status = ""
        if actual is not None and (target or not missing):
            shortage = max(Decimal(0), target - actual)
            if shortage:
                status = "short"
            elif not missing and not unclassified:
                status = "covered"
        rows.append({"name": product.name, "unit": product.get_unit_display(),
                     "plan": target if target or not missing else None, "actual": actual, "shortage": shortage,
                     "status": status, "partial": missing and bool(target)})
    return {"number": barn, "source": source, "rows": rows, "unclassified": unclassified}


def calendar_panel(month, day, today):
    weeks = [
        [day_item if day_item.month == month.month else None for day_item in week]
        for week in Calendar().monthdatescalendar(month.year, month.month)
    ]
    blocks = []
    if day is not None:
        products = list(FeedProduct.objects.filter(plan_product__isnull=True))
        mapping = group_map()
        through = min(today, barns.month_end(month))
        blocks = [_day_comparison(barn, day, through, products, mapping) for barn in range(1, 5)]
    return {"weeks": weeks, "day": day, "today": today, "blocks": blocks, "month": month,
            "caption": f"{MONTH_NAMES[month.month].capitalize()} {month.year}"}
